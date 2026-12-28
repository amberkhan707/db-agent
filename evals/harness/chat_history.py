"""Browser chat directory acceptance, on the local synthetic fixture and disposable Chrome profiles."""
import json
from tempfile import TemporaryDirectory
from time import perf_counter

from playwright.sync_api import expect, sync_playwright

from evals.harness.services import clear, request, send, workspace


def evaluate(capture=None):
    checks, errors, times = {}, [], {}
    with workspace() as (url, api, backend), sync_playwright() as pw, TemporaryDirectory() as profile:
        def launch():
            ctx = pw.chromium.launch_persistent_context(profile, channel="chrome", chromium_sandbox=True,
                                                         viewport={"width": 1366, "height": 865})
            page = ctx.pages[0]
            page.on("pageerror", lambda e: errors.append(type(e).__name__))
            page.clock.install()
            page.goto(url)
            expect(page.locator("#question")).to_be_enabled()
            return ctx, page

        def cleanup(ctx):
            # Only this isolated test browser's own conversations can be selected or removed.
            data = request(ctx, api, "sessions").json()
            if data.get("current"):
                request(ctx, api, "session", "DELETE")
            for chat in data.get("chats", []):
                if chat["id"] != data["current"] and request(ctx, api, "sessions/"+chat["id"]+"/select", "POST").ok:
                    request(ctx, api, "session", "DELETE")

        with backend():
            ctx, page = launch()
            try:
                recents = page.locator("#recent-chats button")
                new = page.locator("#new-chat")
                checks["left_new_chat"] = new.bounding_box()["x"] < 40 and new.is_visible()
                page.locator("#close-sidebar").click()
                expect(page.locator("#sidebar")).to_be_hidden()
                page.locator("#open-sidebar").click()
                checks["collapse_reopen"] = new.is_visible()
                new.click()
                expect(page.locator("#clear-chat")).to_be_visible()
                expect(page.locator("#question")).to_be_enabled()
                a = request(ctx, api, "sessions").json()
                checks["fresh_session"] = bool(a["current"]) and not a["chats"]
                sql = ("SELECT asset_id, record_timestamp, measurement_value FROM lntds_analog_data "
                       "WHERE asset_id='SYN_INV01' ORDER BY record_timestamp DESC")
                send(page, sql)
                expect(recents).to_have_text(["SQL query"])
                checks["private_title"] = "SELECT" not in page.locator("#sidebar").inner_text()
                expect(page.locator("tbody tr").first).to_contain_text("SYN_INV01")
                new.click()
                expect(page.locator(".turn")).to_have_count(0)
                expect(page.locator("#question")).to_be_enabled()
                b = request(ctx, api, "sessions").json()
                checks["separate_session"] = (a["current"] != b["current"] and len(b["chats"]) == 1
                                               and not request(ctx, api, "conversation").json()["turns"])
                send(page, "Hello!")
                expect(recents).to_have_text(["Hello!", "SQL query"])
                checks["latest_first"] = recents.first.get_attribute("aria-current") == "true"
                if capture:
                    capture(page, "desktop")
                send(page, "Run it again")
                checks["no_context_leak"] = not page.locator("tbody").count() and "full question" in page.locator(".turn").last.inner_text()
                other = pw.request.new_context(base_url=api, extra_http_headers={"X-DB-Agent": "1"})
                try:
                    assert other.post("/api/session").ok
                    checks["other_profile"] = (other.get("/api/sessions").json()["chats"] == []
                                               and other.post("/api/sessions/"+a["current"]+"/select").status == 404)
                finally:
                    other.delete("/api/session")
                    other.dispose()
                start = perf_counter()
                recents.last.click()
                expect(page.locator("tbody tr")).to_have_count(10)
                times["restore_table_ms"] = round(1000*(perf_counter()-start), 3)
                checks["restored_table"] = "SYN_INV01" in page.locator("tbody").inner_text()
                send(page, "Thanks")
                expect(recents).to_have_text(["SQL query", "Hello!"])
                checks["stable_title_reordered"] = recents.first.get_attribute("aria-current") == "true"
                page.reload()
                expect(recents).to_have_count(2)
                expect(page.locator("#question")).to_be_enabled()
                checks["reload"] = page.locator(".turn").count() == 2
                page.clock.fast_forward(901000)
                expect(page.locator("#locked")).to_be_visible()
                checks["idle_hides_titles"] = not recents.count() and not page.locator(".turn").count()
                page.locator("#resume").click()
                expect(recents).to_have_count(2)
                expect(page.locator("#question")).to_be_enabled()
                checks["resume_chats"] = page.locator(".turn").count() == 2
                page.set_viewport_size({"width": 390, "height": 844})
                page.locator("#open-sidebar").click()
                expect(recents.first).to_be_visible()
                if capture:
                    capture(page, "mobile")
                page.keyboard.press("Escape")
                expect(new).to_be_hidden()
                page.locator("#open-sidebar").click()
                recents.last.click()
                expect(page.locator(".user-message").first).to_have_text("Hello!")
                checks["mobile_switch"] = (new.is_hidden() and not page.locator("tbody").count()
                                            and page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
            except BaseException:
                cleanup(ctx)
                raise
            finally:
                ctx.close()

        with backend():
            ctx, page = launch()
            try:
                recents = page.locator("#recent-chats button")
                expect(recents).to_have_text(["SQL query", "Hello!"])
                checks["reopen_chrome_and_api"] = page.locator(".user-message").first.inner_text() == "Hello!"
                recents.first.click()
                expect(page.locator(".notice").first).to_contain_text("expired")
                checks["metadata_only"] = not page.locator("tbody").count()
                send(page, "Run it again")
                rows = page.locator(".turn").last.locator("tbody tr")
                expect(rows).to_have_count(10)
                checks["followup_after_restart"] = all("SYN_INV01" in x for x in rows.all_inner_texts())
                clear(page)
                expect(recents).to_have_text(["Hello!"])
                checks["clear_only_one"] = request(ctx, api, "sessions/"+a["current"]+"/select", "POST").status == 404
                recents.first.click()
                expect(page.locator(".user-message").first).to_have_text("Hello!")
                clear(page)
                expect(recents).to_have_count(0)
                checks["clear_all_individually"] = not request(ctx, api, "sessions").json()["chats"]
            finally:
                cleanup(ctx)
                ctx.close()
    checks["no_page_errors"] = not errors
    return {"evidence": "Real Chrome, separate API processes, synthetic ScadaDB, PostgreSQL session store",
            "checks": checks, "timings": times, "pass": all(checks.values())}


if __name__ == "__main__":
    report = evaluate()
    print(json.dumps(report, indent=2))
    raise SystemExit(int(not report["pass"]))
