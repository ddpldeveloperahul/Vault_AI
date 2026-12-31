import io
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from myapp.models import ActivityLog, Job, Screenshot, User
from myapp.utils import get_vault_rules


class JobVaultAPITests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            username="adminuser",
            email="admin@jobvault.ai",
            password="SecurePassword123!",
            role="ADMIN",
        )

    def test_health_api(self):
        res = self.client.get("/api/health")
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertTrue(res.data.get("ok"))

    def test_stats_api(self):
        res = self.client.get("/api/stats")
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertIn("screenshots", res.data)
        self.assertIn("inSheet", res.data)
        self.assertIn("byVault", res.data)

    def test_screenshot_upload_and_auto_extraction(self):
        # Create dummy image file
        dummy_file = SimpleUploadedFile(
            "IMG-20261106-WA0191.jpg",
            b"fake-image-bytes",
            content_type="image/jpeg"
        )
        res = self.client.post("/api/screenshots", {"files": [dummy_file]}, format="multipart")
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        self.assertIn("ids", res.data)
        self.assertEqual(len(res.data["ids"]), 1)

        # Check screenshot created
        shot_id = res.data["ids"][0]
        shot = Screenshot.objects.get(id=shot_id)
        self.assertEqual(shot.stage, "saved")
        self.assertTrue(shot.jobs.exists())

        job = shot.jobs.first()
        self.assertTrue(job.title)
        self.assertIn(job.status, ["synced", "review", "duplicate"])

    def test_jobs_list_and_filter(self):
        shot = Screenshot.objects.create(filename="test.jpg", original_name="test.jpg")
        job = Job.objects.create(
            screenshot=shot,
            title="Python Developer",
            company="Tech Corp",
            location="Dehradun",
            status="synced",
            vault="Early Career Access Vault"
        )

        # List all
        res = self.client.get("/api/jobs")
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertTrue(any(j["title"] == "Python Developer" for j in res.data["items"]))

        # Filter by search
        res_search = self.client.get("/api/jobs?q=Python")
        self.assertEqual(len(res_search.data["items"]), 1)

        # Filter by vault
        res_vault = self.client.get("/api/jobs?vault=Early Career Access Vault")
        self.assertEqual(len(res_vault.data["items"]), 1)

    def test_jobs_and_screenshots_pagination(self):
        shot1 = Screenshot.objects.create(filename="shot1.jpg", original_name="shot1.jpg")
        shot2 = Screenshot.objects.create(filename="shot2.jpg", original_name="shot2.jpg")
        Job.objects.create(screenshot=shot1, title="Dev 1", company="A", status="synced", vault="Default")
        Job.objects.create(screenshot=shot2, title="Dev 2", company="B", status="synced", vault="Default")

        # Test jobs pagination
        res = self.client.get("/api/jobs?page=1&page_size=1")
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertIn("pagination", res.data)
        self.assertEqual(res.data["pagination"]["page"], 1)
        self.assertEqual(res.data["pagination"]["page_size"], 1)
        self.assertEqual(len(res.data["items"]), 1)
        self.assertTrue(res.data["pagination"]["has_next"])

        # Test screenshots pagination
        res_shots = self.client.get("/api/screenshots?page=1&page_size=1")
        self.assertEqual(res_shots.status_code, status.HTTP_200_OK)
        self.assertIn("pagination", res_shots.data)
        self.assertEqual(len(res_shots.data["items"]), 1)
        self.assertEqual(res_shots.data["pagination"]["page_size"], 1)

    def test_job_approve_reject_restore(self):
        shot = Screenshot.objects.create(filename="shot.jpg", original_name="shot.jpg")
        job = Job.objects.create(
            screenshot=shot,
            title="Data Analyst",
            company="Northwind",
            location="Bengaluru",
            exp_min=2.0,
            status="review",
            flags=[]
        )
        
        # Approve
        res = self.client.post(f"/api/jobs/{job.id}/approve")
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        job.refresh_from_db()
        self.assertEqual(job.status, "synced")

        # Reject
        res = self.client.post(f"/api/jobs/{job.id}/reject")
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        job.refresh_from_db()
        self.assertEqual(job.status, "rejected")

        # Restore
        res = self.client.post(f"/api/jobs/{job.id}/restore")
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        job.refresh_from_db()
        self.assertEqual(job.status, "review")

    def test_settings_and_rule_test(self):
        # GET settings
        res = self.client.get("/api/settings")
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertIn("ai", res.data)
        self.assertIn("rules", res.data)
        self.assertIn("vaults", res.data)

        # Test Rule
        res_rule = self.client.post("/api/rules/test", {
            "country": "India",
            "work_mode": "Onsite",
            "exp_min": 1
        }, format="json")
        self.assertEqual(res_rule.status_code, status.HTTP_200_OK)
        self.assertEqual(res_rule.data["vault"], "Early Career Access Vault")

        # Test Remote Rule (Multi-vault: Remote + Experience tier)
        res_remote = self.client.post("/api/rules/test", {
            "country": "India",
            "work_mode": "Remote",
            "exp_min": 3
        }, format="json")
        self.assertEqual(res_remote.status_code, status.HTTP_200_OK)
        self.assertIn("Remote Access Vault", res_remote.data["vault"])
        self.assertIn("Early Career Access Vault", res_remote.data["vault"])

        # Test UAE / Dubai Global Rule (Even if salary is in LPA, Dubai/UAE jobs belong strictly to Global, not India tiers)
        res_uae = self.client.post("/api/rules/test", {
            "country": "UAE",
            "location": "Dubai",
            "exp_min": 12,
            "salary": "Up to ₹80–90 LPA, based on experience"
        }, format="json")
        self.assertEqual(res_uae.status_code, status.HTTP_200_OK)
        self.assertEqual(res_uae.data["vault"], "UAE & Global Access Vault")
        self.assertNotIn("Leadership Access Vault", res_uae.data["vault"])

        # Test Global Remote with USD salary (Multi-vault: Remote + Global)
        res_global_remote = self.client.post("/api/rules/test", {
            "country": "USA",
            "work_mode": "Remote",
            "salary": "$130,000–$160,000/year"
        }, format="json")
        self.assertEqual(res_global_remote.status_code, status.HTTP_200_OK)
        self.assertIn("Remote Access Vault", res_global_remote.data["vault"])
        self.assertIn("UAE & Global Access Vault", res_global_remote.data["vault"])

    def test_export_csv_and_excel(self):
        shot = Screenshot.objects.create(filename="test.jpg", original_name="test.jpg")
        Job.objects.create(
            screenshot=shot,
            title="Senior Architect",
            company="Skyline Design",
            location="Dehradun",
            status="synced",
            vault="Leadership Access Vault"
        )

        # CSV export
        res_csv = self.client.get("/api/export.csv")
        self.assertEqual(res_csv.status_code, status.HTTP_200_OK)
        self.assertEqual(res_csv["Content-Type"], "text/csv")
        self.assertIn(b"Senior Architect", res_csv.content)

        # Excel export
        res_xlsx = self.client.get("/api/export.xlsx")
        self.assertEqual(res_xlsx.status_code, status.HTTP_200_OK)
        self.assertIn("application/vnd.openxmlformats", res_xlsx["Content-Type"])

        import io
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(res_xlsx.content))
        self.assertIn("All Jobs", wb.sheetnames)
        self.assertIn("Leadership Access Vault", wb.sheetnames)

        # 1. Add new custom vault 'saari'
        add_res = self.client.post("/api/vaults", {
            "name": "saari",
            "min_exp": 1.0,
            "max_exp": 3.0,
            "description": "Custom saari vault"
        }, format="json")
        self.assertEqual(add_res.status_code, status.HTTP_201_CREATED)

        # Excel export now includes 'saari' tab
        res_xlsx_new = self.client.get("/api/export.xlsx")
        wb_new = openpyxl.load_workbook(io.BytesIO(res_xlsx_new.content))
        self.assertIn("saari", wb_new.sheetnames)

        # 2. Delete vault 'saari'
        del_res = self.client.delete("/api/vaults", {"name": "saari"}, format="json")
        self.assertEqual(del_res.status_code, status.HTTP_200_OK)

        # Excel export now removes 'saari' tab
        res_xlsx_del = self.client.get("/api/export.xlsx")
        wb_del = openpyxl.load_workbook(io.BytesIO(res_xlsx_del.content))
        self.assertNotIn("saari", wb_del.sheetnames)

    def test_sheet_columns_include_order_rename_and_required(self):
        shot = Screenshot.objects.create(filename="col_test.jpg", original_name="col_test.jpg")
        Job.objects.create(
            screenshot=shot,
            job_id="L-311226-01",
            title="Staff Engineer",
            sector="FinTech",
            company="RazorOps",
            salary="45 LPA",
            location="Bengaluru",
            work_mode="Hybrid",
            source_app="LinkedIn",
            status="synced",
            vault="Leadership Access Vault",
        )

        # Customize columns: reorder Company first, rename Role, include Work Mode,
        # and exclude Location & Sector even though Location is marked required.
        custom_cols = [
            {"key": "company", "label": "Employer", "required": True, "enabled": True},
            {"key": "title", "label": "Position", "required": True, "enabled": True},
            {"key": "work_mode", "label": "Mode", "required": False, "enabled": True},
            {"key": "location", "label": "Location", "required": True, "enabled": False},
            {"key": "sector", "label": "Sector", "required": False, "enabled": False},
        ]
        put_res = self.client.put("/api/settings/columns", custom_cols, format="json")
        self.assertEqual(put_res.status_code, status.HTTP_200_OK)
        loc_saved = [c for c in put_res.data if c["key"] == "location"][0]
        self.assertFalse(loc_saved["enabled"])
        self.assertTrue(loc_saved["required"])

        # CSV should keep S. No. first and reflect order, renamed labels, and excluded columns
        res_csv = self.client.get("/api/export.csv")
        self.assertEqual(res_csv.status_code, status.HTTP_200_OK)
        csv_lines = res_csv.content.decode("utf-8").splitlines()
        self.assertEqual(csv_lines[0], "S. No.,Employer,Position,Mode")
        self.assertEqual(csv_lines[1], "1,RazorOps,Staff Engineer,Hybrid")

        # Excel should also keep S. No. first and reflect exact order, renamed labels, and excluded columns
        import io
        import openpyxl
        res_xlsx = self.client.get("/api/export.xlsx")
        self.assertEqual(res_xlsx.status_code, status.HTTP_200_OK)
        wb = openpyxl.load_workbook(io.BytesIO(res_xlsx.content))
        ws = wb["All Jobs"]
        headers = [cell.value for cell in ws[1]]
        row1 = [cell.value for cell in ws[2]]
        self.assertEqual(headers, ["S. No.", "Employer", "Position", "Mode"])
        self.assertEqual(row1, [1, "RazorOps", "Staff Engineer", "Hybrid"])

        # Required fields check still includes 'location' even though Include is False
        from myapp.utils import get_required_fields
        req_fields = get_required_fields()
        self.assertIn("location", req_fields)
        self.assertIn("company", req_fields)
        self.assertIn("title", req_fields)

    def test_simple_login_and_auth(self):
        login_res = self.client.post("/api/auth/login", {
            "username": "adminuser",
            "password": "SecurePassword123!"
        }, format="json")
        self.assertEqual(login_res.status_code, status.HTTP_200_OK)
        self.assertTrue(login_res.data["success"])
        self.assertIn("tokens", login_res.data)

        # Profile with Bearer
        token = login_res.data["tokens"]["access"]
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        me_res = self.client.get("/api/auth/me")
        self.assertEqual(me_res.status_code, status.HTTP_200_OK)
        self.assertEqual(me_res.data["username"], "adminuser")

    def test_generate_social_content(self):
        shot = Screenshot.objects.create(filename="shot1.jpg", original_name="shot1.jpg", raw_text="Full Stack Python Developer at TechNova")
        job = Job.objects.create(
            screenshot=shot,
            job_id="M-161126-01",
            title="Full Stack Python Developer",
            company="TechNova Solutions",
            location="Bengaluru",
            work_mode="Hybrid",
            exp_min=2.0,
            exp_max=4.0,
            salary="12-18 LPA",
            apply_contact="careers@technova.io",
            status="synced",
            vault="Early Career Access Vault"
        )
        res = self.client.post(f"/api/jobs/{job.id}/generate-content", {}, format="json")
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertTrue(res.data["ok"])
        self.assertIn("linkedin", res.data["content"])
        self.assertIn("instagram", res.data["content"])
        self.assertIn("TechNova Solutions", res.data["content"]["linkedin"])
        self.assertIn("TechNova Solutions", res.data["content"]["instagram"])
        self.assertIn("hashtags", res.data["content"])
        self.assertIn("summary", res.data["content"])
        self.assertNotIn("template", res.data["content"])

    def test_forgot_and_reset_password_flow(self):
        # 1. Request forgot password
        forgot_res = self.client.post("/api/auth/forgot-password", {
            "email": "admin@jobvault.ai"
        }, format="json")
        self.assertEqual(forgot_res.status_code, status.HTTP_200_OK)
        self.assertTrue(forgot_res.data["success"])
        data = forgot_res.data["data"]
        uidb64 = data["uidb64"]
        token = data["token"]
        otp = data["otp"]

        # 2. Verify token
        verify_token_res = self.client.post("/api/auth/verify-reset-token", {
            "uidb64": uidb64,
            "token": token
        }, format="json")
        self.assertEqual(verify_token_res.status_code, status.HTTP_200_OK)
        self.assertTrue(verify_token_res.data["valid"])

        # 3. Verify OTP
        verify_otp_res = self.client.post("/api/auth/verify-reset-token", {
            "email": "admin@jobvault.ai",
            "otp": otp
        }, format="json")
        self.assertEqual(verify_otp_res.status_code, status.HTTP_200_OK)
        self.assertTrue(verify_otp_res.data["valid"])

        # 4. Reset password using token
        new_pass = "BrandNewSecretPassword99!"
        reset_res = self.client.post("/api/auth/reset-password", {
            "uidb64": uidb64,
            "token": token,
            "new_password": new_pass,
            "confirm_new_password": new_pass
        }, format="json")
        self.assertEqual(reset_res.status_code, status.HTTP_200_OK)
        self.assertTrue(reset_res.data["success"])

        # 5. Verify old password fails
        old_login = self.client.post("/api/auth/login", {
            "username": "adminuser",
            "password": "SecurePassword123!"
        }, format="json")
        self.assertEqual(old_login.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(old_login.data["error"], "Invalid username or password.")
        self.admin.refresh_from_db()
        self.assertTrue(self.admin.check_password(new_pass))
        self.assertFalse(self.admin.check_password("SecurePassword123!"))

        # 6. Verify new password succeeds
        new_login = self.client.post("/api/auth/login", {
            "username": "adminuser",
            "password": new_pass
        }, format="json")
        self.assertEqual(new_login.status_code, status.HTTP_200_OK)
        self.assertTrue(new_login.data["success"])

    def test_all_three_upload_cases(self):
        from PIL import Image

        def make_test_img(text="Test"):
            im = Image.new("RGB", (300, 200), color=(240, 240, 240))
            buf = io.BytesIO()
            im.save(buf, format="PNG")
            return buf.getvalue()

        # CASE 1: Single screenshot upload -> 1 job
        img1 = SimpleUploadedFile("single_job.png", make_test_img("Single"), content_type="image/png")
        res_case1 = self.client.post("/api/screenshots", {"files": [img1]}, format="multipart")
        self.assertEqual(res_case1.status_code, status.HTTP_201_CREATED)
        self.assertEqual(len(res_case1.data["ids"]), 1)

        # CASE 2: Batch upload (multiple distinct jobs) -> separate jobs
        img_a = SimpleUploadedFile("batch_job1.png", make_test_img("Job A"), content_type="image/png")
        img_b = SimpleUploadedFile("batch_job2.png", make_test_img("Job B"), content_type="image/png")
        res_case2 = self.client.post("/api/screenshots", {"files": [img_a, img_b], "combine": "false"}, format="multipart")
        self.assertEqual(res_case2.status_code, status.HTTP_201_CREATED)
        self.assertEqual(len(res_case2.data["ids"]), 2)
        self.assertFalse(res_case2.data.get("combined", False))

        # CASE 3: Multi-part upload of 1 job (1 to 4 screenshots) -> 1 consolidated job
        part1 = SimpleUploadedFile("job_part1.png", make_test_img("Header"), content_type="image/png")
        part2 = SimpleUploadedFile("job_part2.png", make_test_img("Skills"), content_type="image/png")
        part3 = SimpleUploadedFile("job_part3.png", make_test_img("Contact"), content_type="image/png")
        res_case3 = self.client.post("/api/screenshots", {"files": [part1, part2, part3], "combine": "true"}, format="multipart")
        self.assertEqual(res_case3.status_code, status.HTTP_201_CREATED)
        self.assertEqual(len(res_case3.data["ids"]), 1)
        self.assertTrue(res_case3.data.get("combined"))
        self.assertEqual(res_case3.data.get("parts_count"), 3)

    def test_boundary_overlapping_vaults(self):
        from myapp.utils import get_job_vault_list, classify_job

        # Case 1: 10 yrs + Remote -> 3 vaults: Remote, Management (5-10), Leadership (10-15)
        v10_remote = get_job_vault_list({"exp_min": 10.0, "exp_max": 10.0, "work_mode": "Remote", "location": "Bengaluru"})
        self.assertIn("Remote Access Vault", v10_remote)
        self.assertIn("Management Access Vault", v10_remote)
        self.assertIn("Leadership Access Vault", v10_remote)
        self.assertNotIn("Executive Access Vault", v10_remote)
        self.assertNotIn("Early Career Access Vault", v10_remote)

        # Case 2: 5 yrs + Onsite -> 2 vaults: Early Career (0-5), Management (5-10)
        v5_onsite = get_job_vault_list({"exp_min": 5.0, "exp_max": 5.0, "work_mode": "Onsite", "location": "Pune"})
        self.assertIn("Early Career Access Vault", v5_onsite)
        self.assertIn("Management Access Vault", v5_onsite)
        self.assertNotIn("Leadership Access Vault", v5_onsite)
        self.assertNotIn("Remote Access Vault", v5_onsite)

        # Case 3: 3 yrs + Onsite -> 1 vault: Early Career only
        v3_onsite = get_job_vault_list({"exp_min": 3.0, "exp_max": 3.0, "work_mode": "Onsite", "location": "Noida"})
        self.assertEqual(v3_onsite, ["Early Career Access Vault"])

        # Case 4: 15 yrs + Onsite -> 2 vaults: Leadership (10-15), Executive (15+)
        v15_onsite = get_job_vault_list({"exp_min": 15.0, "exp_max": 15.0, "work_mode": "Onsite", "location": "Mumbai"})
        self.assertIn("Leadership Access Vault", v15_onsite)
        self.assertIn("Executive Access Vault", v15_onsite)
        self.assertNotIn("Management Access Vault", v15_onsite)
        self.assertNotIn("Early Career Access Vault", v15_onsite)

        # Case 5: 5-15 yrs range + Remote -> 4 vaults: Remote, Early Career (0-5), Management (5-10), Leadership (10-15)
        v5_15_remote = get_job_vault_list({"exp_min": 5.0, "exp_max": 15.0, "work_mode": "Remote", "location": "India"})
        self.assertIn("Remote Access Vault", v5_15_remote)
        self.assertIn("Early Career Access Vault", v5_15_remote)
        self.assertIn("Management Access Vault", v5_15_remote)
        self.assertIn("Leadership Access Vault", v5_15_remote)
        self.assertNotIn("Executive Access Vault", v5_15_remote)

        # Case 6: RulesTestView API with exp_min & exp_max
        res_test = self.client.post("/api/rules/test", {
            "country": "India",
            "work_mode": "Remote",
            "exp_min": 10,
            "exp_max": 10
        }, format="json")
        self.assertEqual(res_test.status_code, status.HTTP_200_OK)
        self.assertIn("Remote Access Vault", res_test.data["vault"])
        self.assertIn("Management Access Vault", res_test.data["vault"])
        self.assertIn("Leadership Access Vault", res_test.data["vault"])

    def test_custom_ai_prompt_management(self):
        from myapp.utils import DEFAULT_PROMPT, build_full_extraction_prompt, get_active_prompt

        # 1. Default prompt state & locked Main AI Prompt
        res_init = self.client.get("/api/settings")
        self.assertEqual(res_init.status_code, status.HTTP_200_OK)
        self.assertEqual(res_init.data["basePrompt"], DEFAULT_PROMPT)
        self.assertEqual(res_init.data["defaultPrompt"], DEFAULT_PROMPT)
        self.assertTrue(res_init.data["isBaseLocked"])
        self.assertFalse(res_init.data["isCustomPrompt"])
        self.assertEqual(get_active_prompt(), DEFAULT_PROMPT)

        # 2. Main AI Prompt stays locked even if customPrompt is sent; extraInstructions is saved & logged
        res_put = self.client.put("/api/settings/ai", {
            "threshold": 85,
            "customPrompt": "Attempted overwrite of locked base prompt",
            "extraInstructions": "Treat WFH as Remote."
        }, format="json")
        self.assertEqual(res_put.status_code, status.HTTP_200_OK)
        self.assertTrue(res_put.data["isCustomPrompt"])
        self.assertTrue(res_put.data["isBaseLocked"])
        self.assertEqual(res_put.data["threshold"], 85)
        self.assertEqual(res_put.data["basePrompt"], DEFAULT_PROMPT)
        self.assertEqual(get_active_prompt(), DEFAULT_PROMPT)
        self.assertIn("Treat WFH as Remote.", res_put.data["prompt"])
        self.assertIn("Treat WFH as Remote.", build_full_extraction_prompt("Treat WFH as Remote."))
        self.assertGreaterEqual(len(res_put.data["promptChangeLogs"]), 1)
        self.assertEqual(res_put.data["promptChangeLogs"][0]["action"], "Added")
        self.assertIn("Treat WFH as Remote.", res_put.data["promptChangeLogs"][0]["added"])

        # 3. Verify GET /api/settings reflects saved extraInstructions and change logs
        res_after = self.client.get("/api/settings")
        self.assertEqual(res_after.status_code, status.HTTP_200_OK)
        self.assertTrue(res_after.data["isCustomPrompt"])
        self.assertEqual(res_after.data["basePrompt"], DEFAULT_PROMPT)
        self.assertIn("Treat WFH as Remote.", res_after.data["prompt"])

        # 4. Step-by-step revert: add a 2nd extra rule, then revert ONLY the latest change
        res_v2 = self.client.put("/api/settings/ai", {
            "extraInstructions": "Treat WFH as Remote.\nExpand BLR to Bengaluru."
        }, format="json")
        self.assertEqual(res_v2.status_code, status.HTTP_200_OK)
        self.assertEqual(res_v2.data["promptHistoryCount"], 2)
        self.assertIn("Expand BLR to Bengaluru.", res_v2.data["prompt"])
        self.assertEqual(res_v2.data["promptChangeLogs"][0]["action"], "Updated")
        self.assertIn("Expand BLR to Bengaluru.", res_v2.data["promptChangeLogs"][0]["added"])

        # Revert latest change -> removes ONLY v2, keeps v1 intact and logs Removed Latest!
        res_rev1 = self.client.put("/api/settings/ai", {"revertLatest": True}, format="json")
        self.assertEqual(res_rev1.status_code, status.HTTP_200_OK)
        self.assertEqual(res_rev1.data["promptHistoryCount"], 1)
        self.assertNotIn("Expand BLR to Bengaluru.", res_rev1.data["prompt"])
        self.assertEqual(res_rev1.data["extraInstructions"], "Treat WFH as Remote.")
        self.assertEqual(res_rev1.data["promptChangeLogs"][0]["action"], "Removed Latest")
        self.assertIn("Expand BLR to Bengaluru.", res_rev1.data["promptChangeLogs"][0]["removed"])

        # Revert again -> returns to default built-in prompt
        res_rev2 = self.client.put("/api/settings/ai", {"revertLatest": True}, format="json")
        self.assertEqual(res_rev2.status_code, status.HTTP_200_OK)
        self.assertEqual(res_rev2.data["promptHistoryCount"], 0)
        self.assertFalse(res_rev2.data["isCustomPrompt"])
        self.assertEqual(res_rev2.data["basePrompt"], DEFAULT_PROMPT)
        self.assertEqual(res_rev2.data["extraInstructions"], "")

        # 5. Reset back to default prompt while keeping extraInstructions if explicitly passed
        res_reset = self.client.put("/api/settings/ai", {
            "resetPrompt": True,
            "extraInstructions": "Keep existing extra rule."
        }, format="json")
        self.assertEqual(res_reset.status_code, status.HTTP_200_OK)
        self.assertTrue(res_reset.data["isCustomPrompt"])
        self.assertEqual(res_reset.data["basePrompt"], DEFAULT_PROMPT)
        self.assertIn("Keep existing extra rule.", res_reset.data["prompt"])

        # 6. Dashboard HTML renders with locked Main AI Prompt (readonly), AI Prompt button, Remove Latest Change, and Change Logs
        res_dash = self.client.get("/dashboard/")
        self.assertEqual(res_dash.status_code, status.HTTP_200_OK)
        self.assertIn(b"openPromptModal", res_dash.content)
        self.assertIn(b"pmRevertBtn", res_dash.content)
        self.assertIn(b"pmChangeLogsList", res_dash.content)
        self.assertIn(b'id="pmBasePrompt" rows="10" readonly', res_dash.content)

        # 7. File sync updates PROMPT cleanly on add and removes on revert
        import os, shutil, tempfile
        from myapp.utils import DEFAULT_PROMPT, sync_prompt_to_utils_file
        utils_path = os.path.join(os.path.dirname(__file__), "utils.py")
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_utils = os.path.join(tmpdir, "utils.py")
            shutil.copyfile(utils_path, tmp_utils)

            added_prompt = DEFAULT_PROMPT + "\n\nAdditional Instructions:\n- Normalize 5L to 5 LPA."
            self.assertTrue(sync_prompt_to_utils_file(added_prompt, target_path=tmp_utils))
            with open(tmp_utils, "r", encoding="utf-8") as f:
                txt_added = f.read()
            self.assertIn("Normalize 5L to 5 LPA.", txt_added)
            self.assertIn("DEFAULT_PROMPT =", txt_added)

            # Revert back to DEFAULT_PROMPT -> removes added line from PROMPT
            self.assertTrue(sync_prompt_to_utils_file(DEFAULT_PROMPT, target_path=tmp_utils))
            with open(tmp_utils, "r", encoding="utf-8") as f:
                txt_reverted = f.read()
            self.assertNotIn("Normalize 5L to 5 LPA.", txt_reverted)

            # 8. Audit file logger & ActivityLog diff tracking
            from myapp.utils import append_audit_file_log
            tmp_log = os.path.join(tmpdir, "changes_audit.log")
            self.assertTrue(append_audit_file_log(
                "AI_PROMPT_UPDATED",
                "Test prompt diff",
                added=["- Normalize 5L to 5 LPA."],
                removed=["- Old temporary rule."],
                target_path=tmp_log,
            ))
            with open(tmp_log, "r", encoding="utf-8") as lf:
                log_txt = lf.read()
            self.assertIn("+ ADDED: - Normalize 5L to 5 LPA.", log_txt)
            self.assertIn("- REMOVED: - Old temporary rule.", log_txt)

        # Verify ActivityLog captured exact + Added and - Removed prompt diff
        self.assertTrue(ActivityLog.objects.filter(details__contains="+ Added").exists())
        self.assertTrue(ActivityLog.objects.filter(details__contains="- Removed").exists())

        # 9. Verify Job & Screenshot deletion audit logs
        s_del = Screenshot.objects.create(filename="del_shot.png", original_name="del_shot.png")
        j_del = Job.objects.create(screenshot=s_del, title="Temp QA Role", status="synced", vault="Default")
        res_jdel = self.client.delete(f"/api/jobs/{j_del.id}")
        self.assertEqual(res_jdel.status_code, status.HTTP_200_OK)
        self.assertTrue(ActivityLog.objects.filter(action="JOB_DELETED", details__contains="Temp QA Role").exists())

        res_sdel = self.client.delete(f"/api/screenshots/{s_del.id}")
        self.assertEqual(res_sdel.status_code, status.HTTP_200_OK)
        self.assertTrue(ActivityLog.objects.filter(action="SCREENSHOT_DELETED", details__contains="del_shot.png").exists())



