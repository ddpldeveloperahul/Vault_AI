import csv
import io
import os
import random
import re
from datetime import timedelta
import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from django.shortcuts import render
from django.conf import settings
from django.core.files.base import ContentFile
from django.core.mail import send_mail
from django.db.models import Count, Q
from django.http import HttpResponse
from django.utils import timezone
from django.contrib.auth.tokens import default_token_generator
from django.utils.http import urlsafe_base64_encode, urlsafe_base64_decode
from django.utils.encoding import force_bytes, force_str
from PIL import Image
from rest_framework import generics, status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.tokens import RefreshToken

from myapp.models import ActivityLog, AppSetting, Job, Screenshot, User
from myapp.serializers import (
    ActivityLogSerializer,
    ChangePasswordSerializer,
    ForgotPasswordSerializer,
    JobSerializer,
    LoginSerializer,
    RegisterSerializer,
    ResetPasswordSerializer,
    ScreenshotSerializer,
    UserSerializer,
    VerifyResetTokenSerializer,
)
from myapp.utils import (
    DEFAULT_PROMPT,
    PROMPT,
    append_audit_file_log,
    build_full_extraction_prompt,
    classify_job,
    calculate_fingerprint,
    compute_prompt_diff,
    generate_job_id,
    get_active_prompt,
    get_expected_job_id_prefix,
    get_ai_settings,
    get_columns_setting,
    get_required_fields,
    get_vault_definitions,
    get_vault_names,
    get_vault_rules,
    normalize_work_mode,
    process_screenshot,
    sanitize_val,
    set_setting,
    sync_prompt_to_utils_file,
)


def index_view(request):
    return render(request, "dashboard.html")


def forgot_password_view(request):
    return render(request, "forgot_password.html")


def get_client_ip(request):
    x_forwarded_for = request.META.get("HTTP_X_FORWARDED_FOR")
    if x_forwarded_for:
        return x_forwarded_for.split(",")[0].strip()
    return request.META.get("REMOTE_ADDR")


# ------------------ System & Health ------------------
class HealthView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        return Response({"ok": True, "provider": "mock", "authRequired": False})


class StatsView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        now = timezone.now()
        today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        week_ago = now - timedelta(days=7)

        total_screenshots = Screenshot.objects.count()
        screenshots_week = Screenshot.objects.filter(created_at__gte=week_ago).count()
        in_sheet = Job.objects.filter(status="synced").count()
        added_today = Job.objects.filter(status="synced", created_at__gte=today_start).count()
        review_count = Job.objects.filter(status="review").count()
        duplicates_count = Job.objects.filter(status="duplicate").count()
        failed_count = Screenshot.objects.filter(stage="failed").count()
        processing_count = Screenshot.objects.exclude(stage__in=["saved", "failed"]).count()

        # by vault counts
        vault_names = get_vault_names()
        by_vault = {}
        for v in vault_names:
            by_vault[v] = Job.objects.filter(status="synced", vault__contains=v).count()

        # by source counts
        by_source_qs = (
            Job.objects.exclude(status="rejected")
            .values("source_app")
            .annotate(n=Count("id"))
            .order_by("-n")
        )
        by_source = [{"source": row["source_app"] or "Other", "n": row["n"]} for row in by_source_qs]

        # days (last 14 days)
        days = []
        for i in range(13, -1, -1):
            d = (now - timedelta(days=i)).date()
            d_str = d.strftime("%Y-%m-%d")
            cnt = Job.objects.filter(status="synced", created_at__date=d).count()
            days.append({"d": d_str, "n": cnt})

        recent_jobs = Job.objects.exclude(status="rejected").order_by("-id")[:8]
        recent_data = JobSerializer(recent_jobs, many=True, context={"request": request}).data

        ai_settings = get_ai_settings()
        queue_info = {
            "queued": Screenshot.objects.filter(stage="received").count(),
            "running": Screenshot.objects.exclude(stage__in=["received", "saved", "failed"]).count(),
        }

        return Response(
            {
                "screenshots": total_screenshots,
                "screenshotsWeek": screenshots_week,
                "inSheet": in_sheet,
                "addedToday": added_today,
                "review": review_count,
                "duplicates": duplicates_count,
                "failed": failed_count,
                "processing": processing_count,
                "byVault": by_vault,
                "bySource": by_source,
                "days": days,
                "recent": recent_data,
                "provider": ai_settings.get("provider", "mock"),
                "threshold": ai_settings.get("threshold", 80),
                "queue": queue_info,
            }
        )


# ------------------ Screenshots ------------------
def stitch_images_vertically(pil_images):
    """Vertically stitches a list of PIL Images into one continuous high-resolution image."""
    if not pil_images:
        return None
    if len(pil_images) == 1:
        return pil_images[0]

    rgb_images = [img.convert("RGB") for img in pil_images]
    max_w = max(img.width for img in rgb_images)
    total_h = sum(img.height for img in rgb_images)

    stitched = Image.new("RGB", (max_w, total_h), (255, 255, 255))
    y = 0
    for img in rgb_images:
        x = (max_w - img.width) // 2
        stitched.paste(img, (x, y))
        y += img.height

    return stitched


class ScreenshotsView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        base_qs = Screenshot.objects.exclude(origin="excel_import").order_by("-id")
        total_count = base_qs.count()

        queue_info = {
            "queued": Screenshot.objects.exclude(origin="excel_import").filter(stage="received").count(),
            "running": Screenshot.objects.exclude(origin="excel_import").exclude(stage__in=["received", "saved", "failed"]).count(),
        }

        page_param = request.query_params.get("page")
        page_size_param = request.query_params.get("page_size")

        if page_param is not None or page_size_param is not None:
            try:
                page = max(1, int(page_param or 1))
            except (ValueError, TypeError):
                page = 1
            try:
                page_size = max(1, min(100, int(page_size_param or 50)))
            except (ValueError, TypeError):
                page_size = 50

            import math
            total_pages = max(1, math.ceil(total_count / page_size)) if total_count > 0 else 1
            if page > total_pages and total_count > 0:
                page = total_pages

            start = (page - 1) * page_size
            end = start + page_size
            items = ScreenshotSerializer(base_qs[start:end], many=True, context={"request": request}).data
            return Response({
                "items": items,
                "queue": queue_info,
                "pagination": {
                    "total": total_count,
                    "page": page,
                    "page_size": page_size,
                    "total_pages": total_pages,
                    "has_next": page < total_pages,
                    "has_prev": page > 1,
                }
            })
        else:
            limit = int(request.query_params.get("limit", 60))
            screenshots = base_qs[:limit]
            items = ScreenshotSerializer(screenshots, many=True, context={"request": request}).data
            return Response({"items": items, "queue": queue_info, "total": total_count})

    def post(self, request):
        files = request.FILES.getlist("files")
        if not files:
            file_obj = request.FILES.get("file")
            if file_obj:
                files = [file_obj]

        if not files:
            return Response({"error": "No files provided"}, status=status.HTTP_400_BAD_REQUEST)

        # Pre-validate PDF page limit (Maximum 100 screenshots/pages per PDF)
        MAX_PDF_PAGES = 100
        for f in files:
            orig_name = f.name or "document.pdf"
            is_pdf = orig_name.lower().endswith(".pdf") or getattr(f, "content_type", "") == "application/pdf"
            if is_pdf:
                f_pos = f.tell() if hasattr(f, "tell") else 0
                try:
                    import pypdfium2 as pdfium
                    pdf_bytes = f.read()
                    if hasattr(f, "seek"):
                        f.seek(f_pos)
                    doc = pdfium.PdfDocument(pdf_bytes)
                    num_pages = len(doc)
                    if num_pages > MAX_PDF_PAGES:
                        return Response(
                            {
                                "error": (
                                    f"PDF '{orig_name}' me {num_pages} screenshots/pages hain. "
                                    f"Ek baar me ek PDF ke andar maximum {MAX_PDF_PAGES} screenshots allowed hain. "
                                    f"Kripya ise 100-100 ke batches me divide karke upload karein."
                                )
                            },
                            status=status.HTTP_400_BAD_REQUEST,
                        )
                    if num_pages == 0:
                        return Response(
                            {"error": f"PDF '{orig_name}' empty hai (0 pages)."},
                            status=status.HTTP_400_BAD_REQUEST,
                        )
                except Exception as e:
                    if hasattr(f, "seek"):
                        f.seek(f_pos)
                    return Response(
                        {"error": f"PDF file '{orig_name}' unreadable ya corrupt hai: {str(e)}"},
                        status=status.HTTP_400_BAD_REQUEST,
                    )

        combine_param = (
            request.data.get("combine")
            or request.query_params.get("combine")
            or request.data.get("is_single_job")
            or request.data.get("single_job")
        )
        is_combine = str(combine_param).lower().strip() in ["true", "1", "yes", "single"]

        ids = []

        # =========================================================================
        # CASE 3: Combine 1 to 4+ screenshots of the SAME job into 1 consolidated job
        # =========================================================================
        if is_combine and len(files) > 1:
            try:
                pil_images = []
                for f in files:
                    orig_name = f.name or "screenshot.png"
                    if orig_name.lower().endswith(".pdf") or getattr(f, "content_type", "") == "application/pdf":
                        import pypdfium2 as pdfium
                        doc = pdfium.PdfDocument(f.read())
                        for page in doc:
                            pil_images.append(page.render(scale=2.0).to_pil())
                    else:
                        pil_images.append(Image.open(f))

                stitched = stitch_images_vertically(pil_images)
                img_io = io.BytesIO()
                stitched.save(img_io, format="PNG")
                img_bytes = img_io.getvalue()

                base_first = os.path.splitext(files[0].name)[0]
                combined_filename = f"combined_{base_first}_{len(pil_images)}parts.png"
                combined_origname = f"{files[0].name} (Combined {len(pil_images)} parts)"

                content_file = ContentFile(img_bytes, name=combined_filename)
                screenshot = Screenshot.objects.create(
                    file=content_file,
                    original_name=combined_origname,
                    filename=combined_filename,
                    size=len(img_bytes),
                    origin="upload",
                    stage="received",
                )
                process_screenshot(screenshot)
                ids.append(screenshot.id)

                ActivityLog.objects.create(
                    action="Upload",
                    details=f"Combined {len(pil_images)} parts into 1 single job ({screenshot.original_name})"
                )
                return Response(
                    {"ids": ids, "combined": True, "parts_count": len(pil_images)},
                    status=status.HTTP_201_CREATED,
                )
            except Exception as e:
                # If stitching throws error, fallback to independent processing below
                pass

        # =========================================================================
        # CASE 1 (1 file = 1 job) & CASE 2 (Multiple separate jobs: 10 files = 10 jobs)
        # =========================================================================
        for f in files:
            orig_name = f.name or "screenshot.jpg"
            is_pdf = orig_name.lower().endswith(".pdf") or getattr(f, "content_type", "") == "application/pdf"

            if is_pdf:
                try:
                    import pypdfium2 as pdfium
                    pdf_bytes = f.read()
                    doc = pdfium.PdfDocument(pdf_bytes)
                    num_pages = len(doc)
                    base_name = os.path.splitext(orig_name)[0]

                    # If combine is active for this single multi-page PDF (Case 3 via PDF):
                    if is_combine and num_pages > 1:
                        pdf_images = [page.render(scale=2.0).to_pil() for page in doc]
                        stitched = stitch_images_vertically(pdf_images)
                        img_io = io.BytesIO()
                        stitched.save(img_io, format="PNG")
                        img_bytes = img_io.getvalue()

                        combined_filename = f"{base_name}_stitched.png"
                        combined_origname = f"{orig_name} (Combined {num_pages} pages)"
                        content_file = ContentFile(img_bytes, name=combined_filename)
                        screenshot = Screenshot.objects.create(
                            file=content_file,
                            original_name=combined_origname,
                            filename=combined_filename,
                            size=len(img_bytes),
                            origin="upload",
                            stage="received",
                        )
                        process_screenshot(screenshot)
                        ids.append(screenshot.id)
                    else:
                        for i, page in enumerate(doc, start=1):
                            rendered_img = page.render(scale=2.0).to_pil()
                            img_io = io.BytesIO()
                            rendered_img.save(img_io, format="PNG")
                            img_bytes = img_io.getvalue()

                            page_orig_name = f"{base_name} (Page {i}).png" if num_pages > 1 else f"{base_name}.png"
                            page_filename = f"{base_name}_p{i}.png" if num_pages > 1 else f"{base_name}.png"

                            content_file = ContentFile(img_bytes, name=page_filename)
                            screenshot = Screenshot.objects.create(
                                file=content_file,
                                original_name=page_orig_name,
                                filename=page_filename,
                                size=len(img_bytes),
                                origin="upload",
                                stage="received",
                            )
                            process_screenshot(screenshot)
                            ids.append(screenshot.id)
                except Exception as e:
                    screenshot = Screenshot.objects.create(
                        file=f,
                        original_name=orig_name,
                        filename=orig_name,
                        size=f.size,
                        origin="upload",
                        stage="failed",
                        error=f"PDF Error: {str(e)}",
                    )
                    ids.append(screenshot.id)
            else:
                screenshot = Screenshot.objects.create(
                    file=f,
                    original_name=orig_name,
                    filename=orig_name,
                    size=f.size,
                    origin="upload",
                    stage="received",
                )
                process_screenshot(screenshot)
                ids.append(screenshot.id)

        count_str = f"{len(ids)} screenshot{'s' if len(ids) > 1 else ''}"
        ActivityLog.objects.create(action="Upload", details=f"{count_str} uploaded")

        return Response({"ids": ids, "combined": False}, status=status.HTTP_201_CREATED)



class ScreenshotRetryView(APIView):
    permission_classes = [AllowAny]

    def post(self, request, pk):
        try:
            screenshot = Screenshot.objects.get(pk=pk)
        except Screenshot.DoesNotExist:
            return Response({"error": "Screenshot not found"}, status=status.HTTP_404_NOT_FOUND)

        # Remove non-synced jobs
        screenshot.jobs.exclude(status="synced").delete()
        screenshot.stage = "received"
        screenshot.save()

        process_screenshot(screenshot)
        return Response({"ok": True})


class ScreenshotDetailView(APIView):
    permission_classes = [AllowAny]

    def delete(self, request, pk):
        try:
            screenshot = Screenshot.objects.get(pk=pk)
        except Screenshot.DoesNotExist:
            return Response({"error": "Screenshot not found"}, status=status.HTTP_404_NOT_FOUND)

        screenshot_name = screenshot.original_name or screenshot.filename or f"Screenshot #{pk}"
        removed_jobs = list(screenshot.jobs.exclude(status="synced").values_list("title", flat=True))
        screenshot.jobs.exclude(status="synced").delete()
        screenshot.delete()
        ActivityLog.objects.create(
            action="SCREENSHOT_DELETED",
            details=f"Deleted screenshot '{screenshot_name}' (removed {len(removed_jobs)} unsynced job(s)).",
            ip_address=get_client_ip(request),
        )
        append_audit_file_log(
            "SCREENSHOT_DELETED",
            f"Deleted screenshot '{screenshot_name}'",
            removed=[screenshot_name] + [f"Unsynced Job: {t}" for t in removed_jobs if t],
        )
        return Response({"ok": True})


# ------------------ Jobs ------------------
class JobsListView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        q = request.query_params.get("q", "").strip()
        vault = request.query_params.get("vault", "all")
        stat = request.query_params.get("status", "all")
        source = request.query_params.get("source", "all")

        queryset = Job.objects.all().select_related("screenshot")

        if stat and stat != "all":
            queryset = queryset.filter(status=stat)
        else:
            queryset = queryset.exclude(status="rejected")

        if vault and vault != "all":
            queryset = queryset.filter(vault__contains=vault)

        if source and source != "all":
            queryset = queryset.filter(source_app=source)

        if q:
            queryset = queryset.filter(
                Q(title__icontains=q)
                | Q(company__icontains=q)
                | Q(location__icontains=q)
                | Q(salary__icontains=q)
            )

        total_count = queryset.count()
        queryset = queryset.order_by("-id")

        page_param = request.query_params.get("page")
        page_size_param = request.query_params.get("page_size")

        if page_param is not None or page_size_param is not None:
            try:
                page = max(1, int(page_param or 1))
            except (ValueError, TypeError):
                page = 1
            try:
                page_size = max(1, min(100, int(page_size_param or 50)))
            except (ValueError, TypeError):
                page_size = 50

            import math
            total_pages = max(1, math.ceil(total_count / page_size)) if total_count > 0 else 1
            if page > total_pages and total_count > 0:
                page = total_pages

            start = (page - 1) * page_size
            end = start + page_size
            items = JobSerializer(queryset[start:end], many=True, context={"request": request}).data

            return Response({
                "items": items,
                "pagination": {
                    "total": total_count,
                    "page": page,
                    "page_size": page_size,
                    "total_pages": total_pages,
                    "has_next": page < total_pages,
                    "has_prev": page > 1,
                }
            })
        else:
            limit = int(request.query_params.get("limit", 50))
            items = JobSerializer(queryset[:limit], many=True, context={"request": request}).data
            return Response({"items": items, "total": total_count})


class JobDetailView(APIView):
    permission_classes = [AllowAny]

    def get(self, request, pk):
        try:
            job = Job.objects.select_related("screenshot").get(pk=pk)
        except Job.DoesNotExist:
            return Response({"error": "Job not found"}, status=status.HTTP_404_NOT_FOUND)
        return Response(JobSerializer(job, context={"request": request}).data)

    def put(self, request, pk):
        try:
            job = Job.objects.get(pk=pk)
        except Job.DoesNotExist:
            return Response({"error": "Job not found"}, status=status.HTTP_404_NOT_FOUND)

        data = request.data
        edit_fields = ["title", "sector", "company", "location", "country", "salary", "qualification", "other_details", "work_mode", "apply_contact", "source_app"]
        for f in edit_fields:
            if f in data:
                val = data[f]
                clean_v = sanitize_val(val)
                if f == "work_mode" and clean_v:
                    clean_v = normalize_work_mode(clean_v)
                setattr(job, f, clean_v)

        for exp_field in ["exp_min", "exp_max"]:
            if exp_field in data:
                v = data[exp_field]
                if v == "" or v is None:
                    job.__dict__[exp_field] = None
                else:
                    try:
                        num = float(v)
                        if num < 0 or num > 60:
                            return Response({"error": "Experience must be between 0 and 60 years"}, status=status.HTTP_400_BAD_REQUEST)
                        job.__dict__[exp_field] = num
                    except ValueError:
                        return Response({"error": "Invalid experience number"}, status=status.HTTP_400_BAD_REQUEST)

        # Update flags
        req_fields = get_required_fields()
        flags = [f for f in req_fields if getattr(job, f) is None]
        job.flags = flags

        # Update vault
        if data.get("vault") and data["vault"] in get_vault_names():
            job.vault = data["vault"]
        else:
            job.vault = classify_job(job.__dict__)

        if not job.job_id or (job.job_id and str(job.job_id)[0] != get_expected_job_id_prefix(job.vault, job.work_mode)):
            job.job_id = generate_job_id(job.vault, work_mode=job.work_mode)

        job.fingerprint = calculate_fingerprint(job.__dict__)
        job.save()

        return Response(JobSerializer(job, context={"request": request}).data)

    def delete(self, request, pk):
        try:
            job = Job.objects.get(pk=pk)
        except Job.DoesNotExist:
            return Response({"error": "Job not found"}, status=status.HTTP_404_NOT_FOUND)
        job_label = f"{job.code} {job.title or 'Untitled'}".strip()
        job.delete()
        ActivityLog.objects.create(
            action="JOB_DELETED",
            details=f"Deleted job '{job_label}'",
            ip_address=get_client_ip(request),
        )
        append_audit_file_log("JOB_DELETED", f"Deleted job '{job_label}'", removed=[job_label])
        return Response({"ok": True})


class JobApproveView(APIView):
    permission_classes = [AllowAny]

    def post(self, request, pk):
        try:
            job = Job.objects.get(pk=pk)
        except Job.DoesNotExist:
            return Response({"error": "Job not found"}, status=status.HTTP_404_NOT_FOUND)

        # Apply any fields passed in body
        data = request.data or {}
        for f in ["title", "sector", "company", "location", "country", "salary", "qualification", "other_details", "work_mode", "apply_contact"]:
            if f in data:
                clean_v = sanitize_val(data[f])
                if f == "work_mode" and clean_v:
                    clean_v = normalize_work_mode(clean_v)
                setattr(job, f, clean_v)

        for exp_field in ["exp_min", "exp_max"]:
            if exp_field in data:
                v = data[exp_field]
                if v == "" or v is None:
                    setattr(job, exp_field, None)
                else:
                    try:
                        setattr(job, exp_field, float(v))
                    except ValueError:
                        pass

        # Ensure job has a title fallback
        if not job.title:
            job.title = "Untitled Job"

        job.status = "synced"
        job.flags = []
        job.confidence = max(job.confidence, 0.99)
        job.vault = classify_job(job.__dict__)
        if not job.job_id or (job.job_id and str(job.job_id)[0] != get_expected_job_id_prefix(job.vault, job.work_mode)):
            job.job_id = generate_job_id(job.vault, work_mode=job.work_mode)
        job.save()

        ActivityLog.objects.create(action="Review", details=f"{job.code} {job.title} approved → {job.vault}")
        return Response(JobSerializer(job, context={"request": request}).data)


class JobRejectView(APIView):
    permission_classes = [AllowAny]

    def post(self, request, pk):
        try:
            job = Job.objects.get(pk=pk)
        except Job.DoesNotExist:
            return Response({"error": "Job not found"}, status=status.HTTP_404_NOT_FOUND)
        job.status = "rejected"
        job.save(update_fields=["status"])
        ActivityLog.objects.create(action="Review", details=f"JV-{job.id} {job.title or ''} rejected")
        return Response({"ok": True})


class JobRestoreView(APIView):
    permission_classes = [AllowAny]

    def post(self, request, pk):
        try:
            job = Job.objects.get(pk=pk)
        except Job.DoesNotExist:
            return Response({"error": "Job not found"}, status=status.HTTP_404_NOT_FOUND)
        job.status = "review"
        job.duplicate_of = None
        job.save(update_fields=["status", "duplicate_of"])
        ActivityLog.objects.create(action="Review", details=f"JV-{job.id} moved back to review")
        return Response(JobSerializer(job, context={"request": request}).data)


class JobGenerateContentView(APIView):
    permission_classes = [AllowAny]

    def post(self, request, pk):
        try:
            job = Job.objects.get(pk=pk)
        except Job.DoesNotExist:
            return Response({"error": "Job not found"}, status=status.HTTP_404_NOT_FOUND)

        platform = request.data.get("platform") or request.query_params.get("platform", "all")
        platform = str(platform).lower().strip()
        tone = request.data.get("tone") or request.query_params.get("tone", "professional")
        seed = request.data.get("seed") or request.query_params.get("seed")
        custom_prompt = request.data.get("custom_prompt") or request.query_params.get("custom_prompt")

        from myapp.utils import generate_social_content, format_social_post_text
        raw_content = generate_social_content(
            job,
            platform=platform,
            tone=tone,
            seed=seed,
            custom_prompt=custom_prompt,
        )

        li_post = format_social_post_text(raw_content.get("linkedin"))
        ig_caption = format_social_post_text(raw_content.get("instagram"))

        if platform == "linkedin":
            content = {
                "platform": "linkedin",
                "post": li_post,
                "linkedin": li_post,
                "hashtags": raw_content.get("hashtags", []),
                "summary": raw_content.get("summary", ""),
                "engine": raw_content.get("engine"),
            }
        elif platform == "instagram":
            content = {
                "platform": "instagram",
                "caption": ig_caption,
                "instagram": ig_caption,
                "hashtags": raw_content.get("hashtags", []),
                "summary": raw_content.get("summary", ""),
                "engine": raw_content.get("engine"),
            }
        else:
            content = {
                "linkedin": li_post,
                "instagram": ig_caption,
                "post": li_post,
                "caption": ig_caption,
                "hashtags": raw_content.get("hashtags", []),
                "summary": raw_content.get("summary", ""),
                "engine": raw_content.get("engine"),
            }

        ActivityLog.objects.create(
            action="Social",
            details=f"Generated {platform.upper()} content for {job.code} {job.title}"
        )

        return Response({
            "ok": True,
            "job_id": job.code,
            "title": job.title,
            "company": job.company,
            "platform": platform,
            "content": content,
        })

    def get(self, request, pk):
        return self.post(request, pk)


# ------------------ Settings ------------------
class SettingsView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        ai = get_ai_settings()
        rules = get_vault_rules()
        columns = get_columns_setting()
        vaults = get_vault_names()

        base_prompt = get_active_prompt(ai)
        prompt_text = build_full_extraction_prompt(ai.get("extraInstructions", ""), ai)

        gemini_configured = bool(os.getenv("GEMINI_API_KEY") or getattr(settings, "GEMINI_API_KEY", ""))
        openai_configured = bool(os.getenv("OPENAI_API_KEY") or getattr(settings, "OPENAI_API_KEY", ""))

        providers = {
            "gemini": {"configured": gemini_configured, "model": "gemini-2.5-flash"},
            "openai": {"configured": openai_configured, "model": "gpt-4o-mini"},
            "mock": {"configured": True, "model": "Demo / Mock Data"},
        }

        return Response(
            {
                "ai": ai,
                "rules": rules,
                "columns": columns,
                "providers": providers,
                "vaults": vaults,
                "prompt": prompt_text,
                "basePrompt": base_prompt,
                "defaultPrompt": DEFAULT_PROMPT,
                "isCustomPrompt": bool(str(ai.get("extraInstructions") or "").strip()),
                "isBaseLocked": True,
                "promptHistoryCount": len(ai.get("promptHistory") or []),
                "promptChangeLogs": list(reversed(ai.get("promptChangeLogs") or [])),
            }
        )


class SettingsAiView(APIView):
    permission_classes = [AllowAny]

    def _ai_response_payload(self, ai):
        return {
            **ai,
            "basePrompt": get_active_prompt(ai),
            "defaultPrompt": DEFAULT_PROMPT,
            "prompt": build_full_extraction_prompt(ai.get("extraInstructions", ""), ai),
            "isCustomPrompt": bool(str(ai.get("extraInstructions") or "").strip()),
            "isBaseLocked": True,
            "promptHistoryCount": len(ai.get("promptHistory") or []),
            "promptChangeLogs": list(reversed(ai.get("promptChangeLogs") or [])),
        }

    def get(self, request):
        ai = get_ai_settings()
        return Response(self._ai_response_payload(ai))

    def put(self, request):
        data = request.data
        ai = get_ai_settings()
        if "threshold" in data:
            ai["threshold"] = int(data["threshold"])
        if "dedupeDays" in data:
            val = int(data["dedupeDays"])
            if val < 1 or val > 365:
                return Response({"error": "Duplicate window must be 1–365 days"}, status=status.HTTP_400_BAD_REQUEST)
            ai["dedupeDays"] = val
        for k in ["strict", "dedupe"]:
            if k in data:
                ai[k] = bool(data[k])
        if "provider" in data:
            ai["provider"] = str(data["provider"])

        prev_extra = str(ai.get("extraInstructions") or "").strip()
        # Base Main AI Prompt is permanently locked (read-only) to protect core JSON rules
        ai["customPrompt"] = ""
        prev_full_prompt = build_full_extraction_prompt(prev_extra, ai)
        history = ai.get("promptHistory")
        if not isinstance(history, list):
            history = []
        else:
            history = list(history)

        change_logs = ai.get("promptChangeLogs")
        if not isinstance(change_logs, list):
            change_logs = []
        else:
            change_logs = list(change_logs)

        prompt_reverted = False
        prompt_changed = False

        if data.get("revertLatest"):
            if history:
                last_state = history.pop()
                ai["extraInstructions"] = str((last_state or {}).get("extraInstructions") or "").strip()
            else:
                ai["extraInstructions"] = ""
            ai["promptHistory"] = history
            prompt_reverted = True
        else:
            if data.get("resetPrompt"):
                ai["extraInstructions"] = str(data.get("extraInstructions") or "").strip() if "extraInstructions" in data else ""
            elif "extraInstructions" in data:
                ai["extraInstructions"] = str(data.get("extraInstructions") or "").strip()

            new_extra = str(ai.get("extraInstructions") or "").strip()
            if new_extra != prev_extra:
                history.append({
                    "customPrompt": "",
                    "extraInstructions": prev_extra,
                })
                ai["promptHistory"] = history[-20:]
                prompt_changed = True

        new_full_prompt = build_full_extraction_prompt(ai.get("extraInstructions", ""), ai)
        added_lines, removed_lines = compute_prompt_diff(prev_full_prompt, new_full_prompt)

        if (prompt_changed or prompt_reverted) and (added_lines or removed_lines):
            if prompt_reverted:
                log_action = "Removed Latest"
            elif not str(ai.get("extraInstructions") or "").strip():
                log_action = "Reset to Default"
            elif not prev_extra:
                log_action = "Added"
            else:
                log_action = "Updated"

            change_logs.append({
                "at": timezone.localtime(timezone.now()).strftime("%d %b %Y, %I:%M %p"),
                "action": log_action,
                "added": added_lines,
                "removed": removed_lines,
            })
            ai["promptChangeLogs"] = change_logs[-50:]

        set_setting("ai", ai)
        if prompt_changed or prompt_reverted:
            sync_prompt_to_utils_file(new_full_prompt)

        diff_summary_parts = []
        if added_lines:
            preview_add = " | ".join(added_lines[:3])
            if len(added_lines) > 3:
                preview_add += f" (+{len(added_lines) - 3} more)"
            diff_summary_parts.append(f"+ Added ({len(added_lines)}): {preview_add}")
        if removed_lines:
            preview_rem = " | ".join(removed_lines[:3])
            if len(removed_lines) > 3:
                preview_rem += f" (+{len(removed_lines) - 3} more)"
            diff_summary_parts.append(f"- Removed ({len(removed_lines)}): {preview_rem}")
        diff_suffix = f" · {' ; '.join(diff_summary_parts)}" if diff_summary_parts else ""

        if prompt_reverted:
            mode_lbl = "custom" if ai.get("extraInstructions") else "default"
            msg = f"Latest AI prompt change removed · reverted to {mode_lbl}{diff_suffix}"
            ActivityLog.objects.create(action="Admin", details=msg[:500], ip_address=get_client_ip(request))
            append_audit_file_log("AI_PROMPT_REVERTED", f"Reverted AI prompt to {mode_lbl}", added=added_lines, removed=removed_lines)
        elif prompt_changed:
            mode_lbl = "custom" if ai.get("extraInstructions") else "default"
            msg = f"AI prompt updated ({mode_lbl}){diff_suffix}"
            ActivityLog.objects.create(action="Admin", details=msg[:500], ip_address=get_client_ip(request))
            append_audit_file_log("AI_PROMPT_UPDATED", f"Updated AI prompt ({mode_lbl})", added=added_lines, removed=removed_lines)
        else:
            ActivityLog.objects.create(action="Admin", details=f"AI settings saved · auto-approve at {ai['threshold']}%", ip_address=get_client_ip(request))

        return Response(self._ai_response_payload(ai))


class SettingsRulesView(APIView):
    permission_classes = [AllowAny]

    def put(self, request):
        r = request.data
        tiers = r.get("tiers", [])
        formatted_tiers = []
        for i, t in enumerate(tiers):
            name = str(t.get("name", "")).strip()
            if not name:
                return Response({"error": f"Tier {i + 1} needs a name"}, status=status.HTTP_400_BAD_REQUEST)
            below = t.get("below")
            if i == len(tiers) - 1:
                below = None
            else:
                try:
                    below = float(below)
                except (TypeError, ValueError):
                    return Response({"error": f"Tier '{name}' needs a number of years"}, status=status.HTTP_400_BAD_REQUEST)
            formatted_tiers.append({"name": name, "below": below})

        home_country = str(r.get("homeCountry", "")).strip()
        remote_vault = str(r.get("remoteVault", "")).strip()
        global_vault = str(r.get("globalVault", "")).strip()

        if not home_country or not remote_vault or not global_vault:
            return Response({"error": "Home country, remote vault and global vault names are required"}, status=status.HTTP_400_BAD_REQUEST)

        rule_data = {
            "homeCountry": home_country,
            "remoteVault": remote_vault,
            "globalVault": global_vault,
            "tiers": formatted_tiers,
        }
        set_setting("rules", rule_data)

        # Re-sort existing jobs
        moved = 0
        for job in Job.objects.all():
            new_vault = classify_job(job.__dict__, rule_data)
            if new_vault != job.vault:
                job.vault = new_vault
                job.save(update_fields=["vault"])
                moved += 1

        ActivityLog.objects.create(action="Admin", details=f"Vault rules updated · {moved} job{'s' if moved != 1 else ''} re-sorted")
        return Response({"rules": rule_data, "moved": moved})


class RulesTestView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        country = request.data.get("country")
        work_mode = request.data.get("work_mode")
        exp_min = request.data.get("exp_min")
        exp_max = request.data.get("exp_max")
        location = request.data.get("location")
        salary = request.data.get("salary")
        try:
            exp_min = float(exp_min) if exp_min not in [None, ""] else None
        except ValueError:
            exp_min = None

        try:
            exp_max = float(exp_max) if exp_max not in [None, ""] else None
        except ValueError:
            exp_max = None

        job_info = {
            "country": country,
            "work_mode": work_mode,
            "exp_min": exp_min,
            "exp_max": exp_max,
            "location": location,
            "salary": salary,
        }
        vault = classify_job(job_info)
        return Response({"vault": vault})


class VaultsManageView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        vault_defs = get_vault_definitions()
        for v in vault_defs:
            v["count"] = Job.objects.filter(status="synced", vault__contains=v["name"]).count()
        rules = get_vault_rules()
        return Response({
            "success": True,
            "homeCountry": rules.get("homeCountry", "India"),
            "remoteVault": rules.get("remoteVault", "Remote Access Vault"),
            "globalVault": rules.get("globalVault", "UAE & Global Access Vault"),
            "vaults": vault_defs,
        })

    def post(self, request):
        name = str(request.data.get("name", "")).strip()
        if not name:
            return Response({"error": "Vault name is required."}, status=status.HTTP_400_BAD_REQUEST)

        rules = get_vault_rules()
        existing_names = [v["name"].lower() for v in get_vault_definitions()]
        if name.lower() in existing_names:
            return Response({"error": f"A vault named '{name}' already exists."}, status=status.HTTP_400_BAD_REQUEST)

        min_exp = request.data.get("min_exp")
        max_exp = request.data.get("max_exp")
        try:
            min_exp = float(min_exp) if min_exp not in [None, "", "null"] else 0.0
        except (ValueError, TypeError):
            min_exp = 0.0

        try:
            max_exp = float(max_exp) if max_exp not in [None, "", "null"] else None
        except (ValueError, TypeError):
            max_exp = None

        description = str(request.data.get("description", "")).strip()
        home = rules.get("homeCountry", "India")
        if not description:
            if max_exp is None:
                description = f"{home} · {int(min_exp) if min_exp.is_integer() else min_exp}+ yrs"
            else:
                description = f"{home} · {int(min_exp) if min_exp.is_integer() else min_exp}–{int(max_exp) if max_exp.is_integer() else max_exp} yrs"

        new_tier = {
            "name": name,
            "min_exp": min_exp,
            "max_exp": max_exp,
            "below": max_exp,
            "description": description,
        }

        tiers = rules.get("tiers", [])
        tiers.append(new_tier)
        tiers.sort(key=lambda x: (x.get("min_exp") or 0.0, 999.0 if x.get("max_exp") is None else (x.get("max_exp") or 0.0)))
        rules["tiers"] = tiers
        set_setting("rules", rules)

        moved = 0
        for job in Job.objects.all():
            new_vault = classify_job(job.__dict__, rules)
            if new_vault != job.vault:
                job.vault = new_vault
                job.save(update_fields=["vault"])
                moved += 1

        ActivityLog.objects.create(
            action="VAULT_CREATED",
            details=f"Admin added new vault '{name}' ({description}). {moved} jobs re-classified.",
            ip_address=get_client_ip(request),
        )
        append_audit_file_log("VAULT_CREATED", f"Added vault '{name}'", added=[f"Vault: {name} ({description})"])

        vault_defs = get_vault_definitions()
        for v in vault_defs:
            v["count"] = Job.objects.filter(status="synced", vault__contains=v["name"]).count()

        return Response({
            "success": True,
            "message": f"Vault '{name}' created successfully.",
            "moved_jobs": moved,
            "vaults": vault_defs,
        }, status=status.HTTP_201_CREATED)

    def put(self, request):
        old_name = str(request.data.get("old_name", "")).strip()
        new_name = str(request.data.get("name", "")).strip()
        if not old_name:
            return Response({"error": "Old vault name is required."}, status=status.HTTP_400_BAD_REQUEST)
        if not new_name:
            new_name = old_name

        rules = get_vault_rules()
        tiers = rules.get("tiers", [])
        vault_descs = rules.setdefault("vaultDescriptions", {})

        is_remote = old_name.lower() == str(rules.get("remoteVault", "")).lower()
        is_global = old_name.lower() == str(rules.get("globalVault", "")).lower()

        min_exp = request.data.get("min_exp")
        max_exp = request.data.get("max_exp")
        try:
            min_exp = float(min_exp) if min_exp not in [None, "", "null"] else None
        except (ValueError, TypeError):
            min_exp = None

        try:
            max_exp = float(max_exp) if max_exp not in [None, "", "null"] else None
        except (ValueError, TypeError):
            max_exp = None

        description = str(request.data.get("description", "")).strip()

        tier_found = False
        if is_remote:
            rules["remoteVault"] = new_name
            if description:
                vault_descs[new_name] = description
            tier_found = True
        elif is_global:
            rules["globalVault"] = new_name
            if description:
                vault_descs[new_name] = description
            tier_found = True
        else:
            for t in tiers:
                if t.get("name", "").strip().lower() == old_name.lower():
                    t["name"] = new_name
                    if min_exp is not None:
                        t["min_exp"] = min_exp
                    if max_exp is not None or "max_exp" in request.data:
                        t["max_exp"] = max_exp
                        t["below"] = max_exp
                    if description:
                        t["description"] = description
                    tier_found = True
                    break

        if not tier_found:
            return Response({"error": f"Vault '{old_name}' not found."}, status=status.HTTP_404_NOT_FOUND)

        tiers.sort(key=lambda x: (x.get("min_exp") or 0.0, 999.0 if x.get("max_exp") is None else (x.get("max_exp") or 0.0)))
        rules["tiers"] = tiers
        set_setting("rules", rules)

        if old_name != new_name:
            for job in Job.objects.filter(vault__contains=old_name):
                parts = [p.strip() for p in job.vault.split(",") if p.strip()]
                new_parts = [new_name if p == old_name else p for p in parts]
                job.vault = ", ".join(new_parts)
                job.save(update_fields=["vault"])

        moved = 0
        for job in Job.objects.all():
            new_vault = classify_job(job.__dict__, rules)
            if new_vault != job.vault:
                job.vault = new_vault
                job.save(update_fields=["vault"])
                moved += 1

        ActivityLog.objects.create(
            action="VAULT_UPDATED",
            details=f"Admin updated vault '{old_name}' -> '{new_name}'. {moved} jobs re-classified.",
            ip_address=get_client_ip(request),
        )

        vault_defs = get_vault_definitions()
        for v in vault_defs:
            v["count"] = Job.objects.filter(status="synced", vault__contains=v["name"]).count()

        return Response({
            "success": True,
            "message": f"Vault '{new_name}' updated successfully.",
            "moved_jobs": moved,
            "vaults": vault_defs,
        }, status=status.HTTP_200_OK)

    def delete(self, request):
        name = str(request.data.get("name") or request.query_params.get("name", "")).strip()
        if not name:
            return Response({"error": "Vault name is required."}, status=status.HTTP_400_BAD_REQUEST)

        rules = get_vault_rules()
        tiers = rules.get("tiers", [])

        if name.lower() == str(rules.get("remoteVault", "")).lower() or name.lower() == str(rules.get("globalVault", "")).lower():
            return Response({"error": f"System vault '{name}' cannot be deleted, but it can be renamed."}, status=status.HTTP_400_BAD_REQUEST)

        if len(tiers) <= 1:
            return Response({"error": "Cannot delete the last remaining experience tier."}, status=status.HTTP_400_BAD_REQUEST)

        new_tiers = [t for t in tiers if t.get("name", "").strip().lower() != name.lower()]
        if len(new_tiers) == len(tiers):
            return Response({"error": f"Vault '{name}' not found."}, status=status.HTTP_404_NOT_FOUND)

        rules["tiers"] = new_tiers
        set_setting("rules", rules)

        moved = 0
        for job in Job.objects.all():
            new_vault = classify_job(job.__dict__, rules)
            if new_vault != job.vault:
                job.vault = new_vault
                job.save(update_fields=["vault"])
                moved += 1

        ActivityLog.objects.create(
            action="VAULT_DELETED",
            details=f"Admin deleted vault '{name}'. {moved} jobs re-classified.",
            ip_address=get_client_ip(request),
        )
        append_audit_file_log("VAULT_DELETED", f"Deleted vault '{name}'", removed=[f"Vault: {name}"])

        vault_defs = get_vault_definitions()
        for v in vault_defs:
            v["count"] = Job.objects.filter(status="synced", vault__contains=v["name"]).count()

        return Response({
            "success": True,
            "message": f"Vault '{name}' deleted successfully.",
            "moved_jobs": moved,
            "vaults": vault_defs,
        }, status=status.HTTP_200_OK)


class VaultDetailManageView(APIView):
    permission_classes = [AllowAny]

    def get(self, request, vault_name):
        vault_defs = get_vault_definitions()
        for v in vault_defs:
            if v["name"].lower() == vault_name.lower():
                v["count"] = Job.objects.filter(status="synced", vault__contains=v["name"]).count()
                return Response({"success": True, "vault": v})
        return Response({"error": f"Vault '{vault_name}' not found."}, status=status.HTTP_404_NOT_FOUND)

    def put(self, request, vault_name):
        request.data["old_name"] = vault_name
        return VaultsManageView().put(request)

    def delete(self, request, vault_name):
        request.data["name"] = vault_name
        return VaultsManageView().delete(request)


class SettingsColumnsView(APIView):
    permission_classes = [AllowAny]

    def put(self, request):
        cols = request.data
        if not isinstance(cols, list):
            return Response({"error": "Columns must be a list"}, status=status.HTTP_400_BAD_REQUEST)

        cleaned = []
        for c in cols:
            if not isinstance(c, dict) or not c.get("key"):
                continue
            item = dict(c)
            item["enabled"] = bool(item.get("enabled", True))
            item["required"] = bool(item.get("required", False))
            item["label"] = str(item.get("label") or item.get("key")).strip()
            cleaned.append(item)

        if not cleaned or not any(c["enabled"] for c in cleaned):
            return Response({"error": "At least one column must be included."}, status=status.HTTP_400_BAD_REQUEST)

        set_setting("columns", cleaned)
        ActivityLog.objects.create(action="Admin", details="Sheet columns updated")
        return Response(cleaned)


class IntegrationsView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        openai_configured = bool(os.getenv("OPENAI_API_KEY") or getattr(settings, "OPENAI_API_KEY", ""))
        gemini_configured = bool(os.getenv("GEMINI_API_KEY") or getattr(settings, "GEMINI_API_KEY", ""))
        active_provider = "openai" if openai_configured else ("gemini" if gemini_configured else "mock")

        return Response(
            {
                "google": {
                    "credentials": False,
                    "drive": {"enabled": False, "pollMinutes": 5, "lastSync": None},
                    "sheets": {"enabled": False, "url": None},
                },
                "providers": {
                    "gemini": {"configured": gemini_configured, "model": "gemini-2.5-flash"},
                    "openai": {"configured": openai_configured, "model": "gpt-4o-mini"},
                    "mock": {"configured": True, "model": "Demo / Mock Data"},
                },
                "active": active_provider,
            }
        )


class ActivityView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        base_qs = ActivityLog.objects.all().order_by("-created_at")
        total_count = base_qs.count()

        page_param = request.query_params.get("page")
        page_size_param = request.query_params.get("page_size")

        if page_param is not None or page_size_param is not None:
            try:
                page = max(1, int(page_param or 1))
            except (ValueError, TypeError):
                page = 1
            try:
                page_size = max(1, min(100, int(page_size_param or 50)))
            except (ValueError, TypeError):
                page_size = 50

            import math
            total_pages = max(1, math.ceil(total_count / page_size)) if total_count > 0 else 1
            if page > total_pages and total_count > 0:
                page = total_pages

            start = (page - 1) * page_size
            end = start + page_size
            items = ActivityLogSerializer(base_qs[start:end], many=True).data
            return Response({
                "items": items,
                "pagination": {
                    "total": total_count,
                    "page": page,
                    "page_size": page_size,
                    "total_pages": total_pages,
                    "has_next": page < total_pages,
                    "has_prev": page > 1,
                }
            })
        else:
            logs = base_qs[:300]
            items = ActivityLogSerializer(logs, many=True).data
            return Response({"items": items, "total": total_count})


# ------------------ Excel & CSV Export ------------------
STANDARD_EXPORT_HEADERS = [
    'S. No.',
    'Job ID',
    'Date',
    'Role',
    'Sector',
    'Company',
    'Salary',
    'Location',
    'Experience',
    'Qualification',
    'Other Details',
    'How to apply'
]

STANDARD_VAULT_SHEETS = [
    'Early Career Access Vault',
    'Executive Access Vault',
    'Leadership Access Vault',
    'Management Access Vault',
    'Remote Access Vault',
    'UAE & Global Access Vault',
]

def format_job_date(job):
    jid = str(job.job_id or "").strip()
    parts = jid.split("-")
    if len(parts) >= 2 and len(parts[1]) == 6 and parts[1].isdigit():
        d, m, y = parts[1][:2], parts[1][2:4], parts[1][4:6]
        return f"{d}-{m}-20{y}"
    if job.created_at:
        return job.created_at.strftime("%d-%m-%Y")
    return ""

COLUMN_WIDTH_BY_KEY = {
    "s_no": 10,
    "job_id": 16,
    "created_at": 14,
    "title": 32,
    "sector": 26,
    "company": 36,
    "salary": 24,
    "location": 26,
    "experience": 18,
    "qualification": 28,
    "other_details": 36,
    "apply_contact": 36,
    "work_mode": 16,
    "vault": 30,
    "source_app": 16,
}

CENTER_ALIGN_KEYS = {"s_no", "job_id", "created_at", "work_mode", "source_app"}


def get_active_export_columns():
    from myapp.utils import DEFAULT_COLUMNS

    cols = get_columns_setting() or DEFAULT_COLUMNS
    active = [c for c in cols if isinstance(c, dict) and c.get("enabled", True) and c.get("key")]
    if not active:
        active = [c for c in DEFAULT_COLUMNS if c.get("enabled", True)]

    has_s_no_cfg = any(isinstance(c, dict) and c.get("key") in ("s_no", "sno") for c in cols)
    if not has_s_no_cfg:
        active = [{"key": "s_no", "label": "S. No.", "required": False, "enabled": True}] + active
    return active


def get_job_column_value(job, key, s_no=None):
    evidence = job.evidence or {}
    if key in ("s_no", "sno"):
        return s_no
    if key == "job_id":
        return job.job_id or job.code or ""
    if key == "created_at":
        return format_job_date(job)
    if key == "title":
        return job.title or ""
    if key == "sector":
        return job.sector or evidence.get("sector") or ""
    if key == "company":
        return job.company or ""
    if key == "salary":
        return job.salary or ""
    if key == "location":
        return job.location or ""
    if key == "experience":
        return evidence.get("exp") or job.experience or ""
    if key == "qualification":
        return job.qualification or evidence.get("qualification") or ""
    if key == "other_details":
        return job.other_details or evidence.get("details") or ""
    if key == "apply_contact":
        return job.apply_contact or ""
    if key == "work_mode":
        return job.work_mode or ""
    if key == "vault":
        return job.vault or ""
    if key == "source_app":
        return job.source_app or ""
    return getattr(job, key, "") or ""


def format_job_export_row(job, s_no, active_cols=None):
    if active_cols is not None:
        return [get_job_column_value(job, c["key"], s_no=s_no) for c in active_cols]
    date_str = format_job_date(job)
    evidence = job.evidence or {}
    sector_val = job.sector or evidence.get("sector") or ""
    exp_val = evidence.get("exp") or job.experience or ""
    qual_val = job.qualification or evidence.get("qualification") or ""
    details_val = job.other_details or evidence.get("details") or ""
    apply_val = job.apply_contact or ""

    return [
        s_no,
        job.job_id or job.code,
        date_str,
        job.title or "",
        sector_val,
        job.company or "",
        job.salary or "",
        job.location or "",
        exp_val,
        qual_val,
        details_val,
        apply_val,
    ]

def job_matches_sheet(job, sheet_name):
    from myapp.utils import get_job_vault_list
    job_dict = job.__dict__ if hasattr(job, "__dict__") else job
    vaults = get_job_vault_list(job_dict)
    stored = str(getattr(job, "vault", "") or "")

    # 1. Exact match in calculated vaults or stored vault string
    if sheet_name in vaults or sheet_name in stored:
        return True

    # 2. Remote matching
    if "Remote" in sheet_name:
        work_mode_str = str(getattr(job, "work_mode", "") or "").lower()
        loc_str = str(getattr(job, "location", "") or "").lower()
        title_str = str(getattr(job, "title", "") or "").lower()
        return (
            "Remote" in vaults
            or "Remote Access Vault" in vaults
            or "Remote" in stored
            or "Remote Access Vault" in stored
            or "remote" in work_mode_str
            or "work from home" in work_mode_str
            or "wfh" in work_mode_str
            or "remote" in loc_str
            or "work from home" in loc_str
            or "wfh" in loc_str
            or "remote" in title_str
            or "work from home" in title_str
            or "wfh" in title_str
        )

    # 3. UAE & Global matching
    if "Global" in sheet_name or "UAE" in sheet_name:
        country = str(getattr(job, "country", "") or "").strip().lower()
        if country in ("null", "none", "n/a", "-", ""):
            country = ""
        sal = str(getattr(job, "salary", "") or "")
        is_inr = "₹" in sal or "inr" in sal.lower() or "lpa" in sal.lower() or "lakh" in sal.lower()
        is_dollar = "$" in sal or "usd" in sal.lower()
        return (
            "Global" in vaults
            or "UAE & Global Access Vault" in vaults
            or "Global" in stored
            or "UAE & Global Access Vault" in stored
            or (bool(country and country != "india" and not is_inr))
            or is_dollar
        )

    # 4. Early Career Access Vault (0-5 yrs)
    if "Early Career" in sheet_name or "Fresher" in sheet_name:
        return (
            "Early Career Access Vault" in vaults
            or "Early Career Access Vault" in stored
            or "India · Fresher" in vaults
            or "India · Fresher" in stored
        )

    # 5. Management Access Vault (5-10 yrs)
    if "Management" in sheet_name:
        return (
            "Management Access Vault" in vaults
            or "Management Access Vault" in stored
            or "India · Junior" in vaults
            or "India · Mid-level" in vaults
            or "India · Junior" in stored
            or "India · Mid-level" in stored
        )

    # 6. Leadership Access Vault (10-15 yrs)
    if "Leadership" in sheet_name or "Leader" in sheet_name or "Senior" in sheet_name:
        return (
            "Leadership Access Vault" in vaults
            or "Leadership Access Vault" in stored
            or "India · Senior" in vaults
            or "India · Senior" in stored
        )

    # 7. Executive Access Vault (15+ yrs)
    if "Executive" in sheet_name:
        exp_hi = job.exp_max if job.exp_max is not None else job.exp_min
        return (
            "Executive Access Vault" in vaults
            or "Executive Access Vault" in stored
            or (exp_hi is not None and exp_hi >= 15)
            or str(getattr(job, "job_id", "")).startswith("E-")
        )

    return False


def get_job_vault_bucket(job):
    jid = str(job.job_id or "").strip().upper()
    if jid.startswith("C-"):
        return "Early Career Access Vault"
    if jid.startswith("E-"):
        return "Executive Access Vault"
    if jid.startswith("L-"):
        return "Leadership Access Vault"
    if jid.startswith("M-"):
        return "Management Access Vault"
    if jid.startswith("R-"):
        return "Remote Access Vault"
    if jid.startswith("G-"):
        return "UAE & Global Access Vault"

    v = str(job.vault or "").strip()
    if "Remote" in v:
        return "Remote Access Vault"
    if "Global" in v or "UAE" in v:
        return "UAE & Global Access Vault"
    if "Executive" in v:
        return "Executive Access Vault"
    if "Leadership" in v or "Senior" in v or "Leader" in v:
        return "Leadership Access Vault"
    if "Management" in v or "Junior" in v or "Mid" in v:
        return "Management Access Vault"
    if "Early" in v or "Fresher" in v or "Career" in v:
        return "Early Career Access Vault"

    return "Early Career Access Vault"


class ExportCsvView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        vault = request.query_params.get("vault", "all")
        source = request.query_params.get("source", "all")
        stat = request.query_params.get("status", "synced")
        q = request.query_params.get("q", "").strip()

        qs = Job.objects.all().select_related("screenshot")
        if stat and stat != "all":
            qs = qs.filter(status=stat)
        if vault and vault != "all":
            matching_ids = [j.id for j in qs if job_matches_sheet(j, vault) or vault in str(j.vault or "")]
            qs = qs.filter(id__in=matching_ids)
        if source and source != "all":
            qs = qs.filter(source_app=source)
        if q:
            qs = qs.filter(Q(title__icontains=q) | Q(company__icontains=q) | Q(location__icontains=q) | Q(job_id__icontains=q))

        qs = qs.order_by("id")

        active_cols = get_active_export_columns()
        headers = [str(c.get("label") or c.get("key")).strip() for c in active_cols]

        response = HttpResponse(content_type="text/csv")
        response["Content-Disposition"] = 'attachment; filename="Website_Load_Export.csv"'
        writer = csv.writer(response)
        writer.writerow(headers)

        for idx, job in enumerate(qs, start=1):
            writer.writerow(format_job_export_row(job, idx, active_cols=active_cols))

        return response


class ExportExcelView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        from openpyxl.utils import get_column_letter

        vault_filter = request.query_params.get("vault", "all")
        source = request.query_params.get("source", "all")
        stat = request.query_params.get("status", "synced")
        q = request.query_params.get("q", "").strip()

        qs = Job.objects.all().select_related("screenshot")
        if stat and stat != "all":
            qs = qs.filter(status=stat)
        if source and source != "all":
            qs = qs.filter(source_app=source)
        if q:
            qs = qs.filter(Q(title__icontains=q) | Q(company__icontains=q) | Q(location__icontains=q) | Q(job_id__icontains=q))

        qs = list(qs.order_by("id"))

        active_cols = get_active_export_columns()
        headers = [str(c.get("label") or c.get("key")).strip() for c in active_cols]

        wb = openpyxl.Workbook()
        header_fill = PatternFill(start_color="15202C", end_color="15202C", fill_type="solid")
        header_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
        header_align = Alignment(horizontal="center", vertical="center", wrap_text=True)

        data_font = Font(name="Calibri", size=10)
        align_center = Alignment(horizontal="center", vertical="center")
        align_left = Alignment(horizontal="left", vertical="center", wrap_text=True)

        thin_border = Border(
            left=Side(style='thin', color='E0E0E0'),
            right=Side(style='thin', color='E0E0E0'),
            top=Side(style='thin', color='E0E0E0'),
            bottom=Side(style='thin', color='E0E0E0')
        )

        def populate_sheet(ws, jobs_list):
            ws.row_dimensions[1].height = 26
            ws.append(headers)
            for col_idx in range(1, len(headers) + 1):
                cell = ws.cell(row=1, column=col_idx)
                cell.fill = header_fill
                cell.font = header_font
                cell.alignment = header_align

            for idx, job in enumerate(jobs_list, start=1):
                row_data = format_job_export_row(job, idx, active_cols=active_cols)
                ws.append(row_data)
                row_num = idx + 1
                ws.row_dimensions[row_num].height = 22
                for col_idx, col_def in enumerate(active_cols, start=1):
                    c = ws.cell(row=row_num, column=col_idx)
                    c.font = data_font
                    c.border = thin_border
                    if col_def["key"] in CENTER_ALIGN_KEYS:
                        c.alignment = align_center
                    else:
                        c.alignment = align_left

            for col_idx, col_def in enumerate(active_cols, start=1):
                letter = get_column_letter(col_idx)
                ws.column_dimensions[letter].width = COLUMN_WIDTH_BY_KEY.get(col_def["key"], 24)

            if ws.max_row > 1 and active_cols:
                ws.auto_filter.ref = f"A1:{get_column_letter(len(active_cols))}{ws.max_row}"

        if vault_filter and vault_filter != "all":
            target_name = vault_filter
            filtered_jobs = [j for j in qs if job_matches_sheet(j, target_name) or target_name.lower() in str(j.vault or "").lower()]
            ws_single = wb.active
            clean_title = re.sub(r'[\\/*?:\[\]]', '_', str(target_name))[:31].strip() or "Vault"
            ws_single.title = clean_title
            populate_sheet(ws_single, filtered_jobs)
        else:
            ws_all = wb.active
            ws_all.title = "All Jobs"
            populate_sheet(ws_all, qs)

            active_vaults = get_vault_names() or STANDARD_VAULT_SHEETS
            existing_sheet_titles = {"all jobs"}
            for sheet_name in active_vaults:
                vault_jobs = [j for j in qs if job_matches_sheet(j, sheet_name) or sheet_name.lower() in str(j.vault or "").lower()]
                clean_title = re.sub(r'[\\/*?:\[\]]', '_', str(sheet_name))[:31].strip() or "Vault"
                base_title = clean_title
                counter = 1
                while clean_title.lower() in existing_sheet_titles:
                    clean_title = f"{base_title[:28]}_{counter}"
                    counter += 1
                existing_sheet_titles.add(clean_title.lower())

                ws_v = wb.create_sheet(title=clean_title)
                populate_sheet(ws_v, vault_jobs)

        out = io.BytesIO()
        wb.save(out)
        out.seek(0)

        response = HttpResponse(
            out.getvalue(),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        response["Content-Disposition"] = 'attachment; filename="Website_Load_Export.xlsx"'
        return response


# ------------------ Auth ------------------
class RegisterView(generics.CreateAPIView):
    permission_classes = [AllowAny]
    serializer_class = RegisterSerializer

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = serializer.save()

        refresh = RefreshToken.for_user(user)

        ActivityLog.objects.create(
            actor=user,
            action="ADMIN_SIGNUP",
            details=f"Admin '{user.username}' registered successfully.",
            ip_address=get_client_ip(request),
        )

        return Response(
            {
                "success": True,
                "message": "Admin registered successfully.",
                "user": UserSerializer(user).data,
                "tokens": {
                    "refresh": str(refresh),
                    "access": str(refresh.access_token),
                },
            },
            status=status.HTTP_201_CREATED,
        )


SignupAPIView = RegisterView


class LoginView(APIView):
    permission_classes = [AllowAny]

    def post(self, request, *args, **kwargs):
        serializer = LoginSerializer(data=request.data)
        if not serializer.is_valid():
            error_msg = "Invalid username or password."
            if "non_field_errors" in serializer.errors and serializer.errors["non_field_errors"]:
                error_msg = serializer.errors["non_field_errors"][0]
            elif serializer.errors:
                first_k = list(serializer.errors.keys())[0]
                first_v = serializer.errors[first_k]
                error_msg = first_v[0] if isinstance(first_v, list) else str(first_v)
            return Response(
                {"error": error_msg, "detail": error_msg, "errors": serializer.errors},
                status=status.HTTP_400_BAD_REQUEST,
            )

        user = serializer.validated_data["user"]
        refresh = RefreshToken.for_user(user)

        ActivityLog.objects.create(
            actor=user,
            action="ADMIN_LOGIN",
            details=f"Admin '{user.username}' logged in successfully.",
            ip_address=get_client_ip(request),
        )

        return Response(
            {
                "token": str(refresh.access_token),
                "success": True,
                "message": "Login successful.",
                "user": UserSerializer(user).data,
                "tokens": {
                    "refresh": str(refresh),
                    "access": str(refresh.access_token),
                },
            },
            status=status.HTTP_200_OK,
        )


LoginAPIView = LoginView


class UserProfileView(generics.RetrieveUpdateAPIView):
    permission_classes = [IsAuthenticated]
    serializer_class = UserSerializer

    def get_object(self):
        return self.request.user


class LogoutView(APIView):
    permission_classes = [AllowAny]

    def post(self, request, *args, **kwargs):
        refresh_token = request.data.get("refresh")
        if refresh_token:
            try:
                token = RefreshToken(refresh_token)
                token.blacklist()
            except Exception:
                pass

        user = request.user if request.user and request.user.is_authenticated else User.objects.filter(is_active=True).first()
        ActivityLog.objects.create(
            actor=user,
            action="ADMIN_LOGOUT",
            details="Admin logged out.",
            ip_address=get_client_ip(request),
        )

        return Response(
            {"success": True, "message": "Successfully logged out."},
            status=status.HTTP_200_OK,
        )


LogoutAPIView = LogoutView


class ChangePasswordView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, *args, **kwargs):
        serializer = ChangePasswordSerializer(
            data=request.data, context={"request": request}
        )
        serializer.is_valid(raise_exception=True)

        user = request.user
        user.set_password(serializer.validated_data["new_password"])
        user.save()

        ActivityLog.objects.create(
            actor=user,
            action="ADMIN_PASSWORD_CHANGE",
            details=f"Admin '{user.username}' updated their password.",
            ip_address=get_client_ip(request),
        )

        return Response(
            {"success": True, "message": "Password changed successfully."},
            status=status.HTTP_200_OK,
        )


class ForgotPasswordView(APIView):
    permission_classes = [AllowAny]

    def post(self, request, *args, **kwargs):
        serializer = ForgotPasswordSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        email_or_user = serializer.validated_data["email"]

        user = User.objects.filter(Q(email__iexact=email_or_user) | Q(username__iexact=email_or_user)).first()
        if not user:
            return Response({"error": "No user found with this email."}, status=status.HTTP_404_NOT_FOUND)

        uidb64 = urlsafe_base64_encode(force_bytes(user.pk))
        token = default_token_generator.make_token(user)
        otp = f"{random.randint(100000, 999999)}"

        expires_at = timezone.now() + timedelta(minutes=15)
        AppSetting.objects.update_or_create(
            key=f"reset_otp_{user.id}",
            defaults={"value": {"otp": otp, "expires_at": expires_at.isoformat()}}
        )

        target_email = user.email or (email_or_user if "@" in email_or_user else None)
        email_sent = False
        email_err = None

        if target_email:
            subject = "JobVault AI — Password Reset Verification"
            body = (
                f"Hello {user.username},\n\n"
                f"You requested to reset your password for JobVault AI.\n\n"
                f"Your 6-Digit Verification OTP: {otp}\n"
                f"Reset Token: {token}\n"
                f"User ID (UID): {uidb64}\n\n"
                f"This code will expire in 15 minutes.\n"
                f"If you did not request this, please ignore this email.\n\n"
                f"— JobVault AI Security Team"
            )
            html_body = f"""
            <div style="font-family: Arial, sans-serif; max-width: 520px; margin: 0 auto; padding: 24px; border: 1px solid #e2e8f0; border-radius: 8px; background-color: #ffffff;">
                <div style="border-bottom: 2px solid #eab308; padding-bottom: 12px; margin-bottom: 20px;">
                    <h2 style="margin: 0; color: #0f172a;">JobVault AI</h2>
                    <span style="font-size: 12px; color: #64748b;">Recruitment Automation Security</span>
                </div>
                <p style="color: #334155; font-size: 15px;">Hello <b>{user.username}</b>,</p>
                <p style="color: #475569; font-size: 14px; line-height: 1.5;">You requested to reset your password for your JobVault AI workspace.</p>
                <div style="background: #f8fafc; border: 1px dashed #cbd5e1; border-radius: 6px; padding: 16px; text-align: center; margin: 20px 0;">
                    <span style="font-size: 12px; color: #64748b; text-transform: uppercase; letter-spacing: 0.05em; display: block; margin-bottom: 6px;">Your 6-Digit Verification Code</span>
                    <span style="font-size: 28px; font-weight: 700; letter-spacing: 6px; color: #b45309; font-family: monospace;">{otp}</span>
                </div>
                <p style="color: #64748b; font-size: 12px;">This verification code will expire in <b>15 minutes</b>. If you did not request a password reset, please safely ignore this message.</p>
                <hr style="border: 0; border-top: 1px solid #e2e8f0; margin: 24px 0 16px;">
                <p style="font-size: 11px; color: #94a3b8; margin: 0;">— JobVault AI Automated Security System</p>
            </div>
            """
            try:
                from_email = getattr(settings, "DEFAULT_FROM_EMAIL", settings.EMAIL_HOST_USER)
                send_mail(subject, body, from_email, [target_email], html_message=html_body, fail_silently=False)
                email_sent = True
            except Exception as e:
                email_err = str(e)
                import logging
                logging.getLogger(__name__).error(f"Failed to send reset email to {target_email}: {e}")

        ActivityLog.objects.create(
            actor=user,
            action="PASSWORD_RESET_REQUEST",
            details=f"Password reset requested for '{user.username}' ({target_email or user.email}). Email sent: {email_sent}.",
            ip_address=get_client_ip(request),
        )

        return Response(
            {
                "success": True,
                "email_sent": email_sent,
                "message": f"Verification code has been sent to {target_email}." if email_sent else "Password reset instructions and verification code have been generated.",
                "data": {
                    "email": target_email or user.email,
                    "username": user.username,
                    "uidb64": uidb64,
                    "token": token,
                    "otp": otp,
                    "expires_in_minutes": 15,
                },
            },
            status=status.HTTP_200_OK,
        )


class VerifyResetTokenView(APIView):
    permission_classes = [AllowAny]

    def post(self, request, *args, **kwargs):
        serializer = VerifyResetTokenSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        data = serializer.validated_data
        uidb64 = data.get("uidb64")
        token = data.get("token")
        email = data.get("email")
        otp = data.get("otp")

        user = None
        if uidb64:
            try:
                user_id = force_str(urlsafe_base64_decode(uidb64))
                user = User.objects.filter(pk=user_id, is_active=True).first()
            except Exception:
                user = None
        elif email:
            user = User.objects.filter(Q(email__iexact=email) | Q(username__iexact=email), is_active=True).first()

        if not user:
            return Response({"valid": False, "error": "Invalid user account or token."}, status=status.HTTP_400_BAD_REQUEST)

        # 1. Check OTP
        if otp:
            otp_obj = AppSetting.objects.filter(key=f"reset_otp_{user.id}").first()
            if not otp_obj or not isinstance(otp_obj.value, dict):
                return Response({"valid": False, "error": "No pending reset request found or OTP expired."}, status=status.HTTP_400_BAD_REQUEST)
            stored_otp = otp_obj.value.get("otp")
            expires_at_str = otp_obj.value.get("expires_at")
            if stored_otp != otp:
                return Response({"valid": False, "error": "Incorrect OTP code."}, status=status.HTTP_400_BAD_REQUEST)
            if expires_at_str and timezone.now() > timezone.datetime.fromisoformat(expires_at_str):
                return Response({"valid": False, "error": "OTP has expired."}, status=status.HTTP_400_BAD_REQUEST)
            return Response({"valid": True, "message": "OTP is valid.", "email": user.email})

        # 2. Check Token
        if token:
            if not default_token_generator.check_token(user, token):
                return Response({"valid": False, "error": "Invalid or expired token."}, status=status.HTTP_400_BAD_REQUEST)
            return Response({"valid": True, "message": "Token is valid.", "email": user.email})

        return Response({"valid": False, "error": "Token or OTP verification failed."}, status=status.HTTP_400_BAD_REQUEST)


class ResetPasswordConfirmView(APIView):
    permission_classes = [AllowAny]

    def post(self, request, *args, **kwargs):
        serializer = ResetPasswordSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        data = serializer.validated_data
        uidb64 = data.get("uidb64")
        token = data.get("token")
        email = data.get("email")
        otp = data.get("otp")
        new_password = data["new_password"]

        user = None
        if uidb64:
            try:
                user_id = force_str(urlsafe_base64_decode(uidb64))
                user = User.objects.filter(pk=user_id, is_active=True).first()
            except Exception:
                user = None
        elif email:
            user = User.objects.filter(Q(email__iexact=email) | Q(username__iexact=email), is_active=True).first()

        if not user:
            return Response({"error": "User account not found."}, status=status.HTTP_404_NOT_FOUND)

        is_verified = False
        # 1. Verify via OTP
        if otp:
            otp_obj = AppSetting.objects.filter(key=f"reset_otp_{user.id}").first()
            if otp_obj and isinstance(otp_obj.value, dict):
                stored_otp = otp_obj.value.get("otp")
                expires_at_str = otp_obj.value.get("expires_at")
                if stored_otp == otp:
                    if not expires_at_str or timezone.now() <= timezone.datetime.fromisoformat(expires_at_str):
                        is_verified = True
            if not is_verified:
                return Response({"error": "Invalid or expired OTP code."}, status=status.HTTP_400_BAD_REQUEST)

        # 2. Verify via Token
        elif token:
            if default_token_generator.check_token(user, token):
                is_verified = True
            else:
                return Response({"error": "Invalid or expired reset token."}, status=status.HTTP_400_BAD_REQUEST)

        if not is_verified:
            return Response({"error": "Verification failed."}, status=status.HTTP_400_BAD_REQUEST)

        # Set new password
        user.set_password(new_password)
        user.save()

        # Invalidate OTP
        AppSetting.objects.filter(key=f"reset_otp_{user.id}").delete()

        ActivityLog.objects.create(
            actor=user,
            action="ADMIN_PASSWORD_RESET",
            details=f"Admin '{user.username}' reset their password via verification code/token.",
            ip_address=get_client_ip(request),
        )

        return Response(
            {
                "success": True,
                "message": "Password has been successfully reset. You can now login with your new password.",
            },
            status=status.HTTP_200_OK,
        )

