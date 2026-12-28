"""Browser acceptance. Default uses disposable ports. --live uses the running local fixture and IFM."""
from contextlib import contextmanager
import argparse
import csv
import json
import os
import socket
import subprocess
import sys
import re
from decimal import Decimal
import time
from urllib.request import urlopen

from dotenv import dotenv_values
from playwright.sync_api import expect, sync_playwright

from backend.settings import ROOT


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@contextmanager
def service(command, url, env):
    proc = subprocess.Popen(command, cwd=ROOT, env={**os.environ, **env}, stdout=subprocess.DEVNULL)
    try:
        for _ in range(200):
            if proc.poll() is not None:
                raise RuntimeError("Temporary service exited during startup")
            try:
                with urlopen(url, timeout=1) as response:
                    if response.status == 200:
                        break
            except OSError:
                time.sleep(.1)
        else:
            raise RuntimeError("Temporary service did not become ready")
        yield
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


@contextmanager
def workspace():
    ui, api = free_port(), free_port()
    while ui == api:
        api = free_port()
    url = f"http://127.0.0.1:{ui}"
    ports = {"UI_PORT": str(ui), "API_PORT": str(api), "DB_AGENT_FIXTURE": "1"}
    command = [sys.executable, "-m", "uvicorn", "--host", "127.0.0.1", "--no-access-log",
               "--log-level", "error", "--no-proxy-headers"]
    api_url = f"http://127.0.0.1:{api}"
    with service([*command, "backend.web:app", "--port", str(ui)], url, ports):
        def backend():
            return service([*command, "backend.api:create_app", "--factory", "--port", str(api)],
                           api_url + "/api/health", ports)
        yield url, api_url, backend


def send(page, question):
    field = page.locator("#question")
    expect(field).to_be_enabled(timeout=10000)
    start = time.perf_counter()
    field.fill(question)
    with page.expect_response(lambda r: r.url.endswith("/api/queries") and r.request.method == "POST") as accepted:
        page.locator("#send").click()
    request_id = accepted.value.json()["id"]
    expect(field).to_be_enabled(timeout=180000)
    return request_id, round(1000*(time.perf_counter()-start), 3)


def clear(page):
    page.locator("#clear-chat").click()
    page.locator("#confirm-clear button[value=clear]").click()
    expect(page.locator("#landing")).to_be_visible()
    expect(page.locator("#clear-chat")).to_be_hidden()


def request(ctx, api, path, method="GET"):
    return ctx.request.fetch(api+"/api/"+path, method=method, headers={"X-DB-Agent": "1"})


def read_csv(page, turn):
    with page.expect_download() as event:
        turn.locator(".download").click()
    with event.value.path().open(newline="", encoding="utf-8") as stream:
        return list(csv.reader(stream))


def controls(pw, browser, url, api):
    """Use a scripted slow job and virtual browser time. Sessions and clear use the actual API."""
    ctx = browser.new_context()
    page = ctx.new_page()
    page.clock.install()
    page.goto(url)
    expect(page.locator("#question")).to_be_enabled()
    checks = {}

    def slow_job(route):
        status = "cancelled" if route.request.url.endswith("/cancel") else "working"
        route.fulfill(status=200, headers={"Access-Control-Allow-Origin": url,
                                          "Access-Control-Allow-Credentials": "true"},
                      json={"id": "waiting", "status": status, "progress": "Reading the historian",
                            "question": "Browser check", "can_cancel": True, "message": "Request stopped."})

    page.route(api+"/api/queries**", slow_job)
    previous = None
    try:
        page.locator("#question").fill("Browser check")
        page.locator("#question").press("Enter")
        expect(page.locator("#stop")).to_be_enabled()
        page.locator("#stop").click()
        expect(page.locator(".answer")).to_have_text("Request stopped.")
        checks["stop_scripted"] = page.locator("#question").is_enabled()
        page.clock.fast_forward(901000)
        expect(page.locator("#resume")).to_be_visible()
        checks["idle_browser_clock"] = page.locator(".turn").count() == 0 and page.locator("#question").is_disabled()
        page.locator("#resume").click()
        expect(page.locator("#question")).to_be_enabled()
        checks["resume"] = page.locator("#locked").is_hidden()
        original = request(ctx, api, "sessions").json()["current"]
        previous = pw.request.new_context(storage_state=ctx.storage_state())
        with page.expect_response(lambda r: r.request.method == "POST" and r.url == api+"/api/session"):
            page.locator("#new-chat").click()
        expect(page.locator("#question")).to_be_enabled()
        current = request(ctx, api, "sessions").json()["current"]
        checks["new_chat"] = bool(original and current and original != current) and page.locator("#landing").is_visible()
    finally:
        if previous:
            previous.delete(api+"/api/session", headers={"X-DB-Agent": "1"})
            previous.dispose()
        if ctx.cookies():
            request(ctx, api, "session", "DELETE")
        ctx.close()
    return checks


def evaluate():
    checks = {}
    with workspace() as (url, api, backend), sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome", chromium_sandbox=True)
        first, second = browser.new_context(), browser.new_context()
        page = first.new_page()
        errors = []
        page.on("pageerror", lambda e: errors.append(type(e).__name__))
        page.goto(url)
        page.wait_for_selector("#reconnect", timeout=8000)
        checks["offline"] = page.locator("#question").is_disabled() and page.locator("#reconnect").is_visible()
        checks["logos"] = page.locator("header img").evaluate_all("imgs => imgs.length === 2 && imgs.every(i=>i.naturalWidth > 0)")
        checks["static_only"] = all(first.request.get(url+path).status == 404
                                    for path in ("/.env", "/config/agent_config.json", "/backend/main.py"))
        with backend():
            try:
                page.locator("#reconnect").click()
                expect(page.locator("#question")).to_be_enabled()
                checks["reconnected"] = page.locator("#workspace-status").inner_text() == "Ready"
                job, _ = send(page, "SELECT asset_id, record_timestamp, measurement_value "
                                     "FROM lntds_analog_data ORDER BY record_timestamp DESC")
                result = request(first, api, "queries/"+job).json()
                turn = page.locator(".turn").last
                checks["cookie"] = any(c["httpOnly"] and c["sameSite"] == "Strict" for c in first.cookies())
                checks["preview"] = turn.locator("tbody tr").count() == 10 and result["returned_rows"] == 2958
                checks["private"] = "SELECT" not in turn.inner_text() and "SQL query" in turn.inner_text()
                turn.locator("input[type=search]").fill("inv01")
                turn.get_by_text("Apply", exact=True).click()
                expect(turn.locator(".range")).to_contain_text("1,479")
                for order in ("ascending", "descending"):
                    turn.locator("th").nth(2).locator("button").click()
                    expect(turn.locator("th").nth(2)).to_have_attribute("aria-sort", order)
                turn.get_by_label("Next page").click()
                expect(turn.locator(".position")).to_have_text("Page 2 of 148")
                rows = read_csv(page, turn)
                expected = sorted((r for r in rows[1:] if r[0] == "SYN_INV01"), key=lambda r: float(r[2]), reverse=True)
                checks["csv"] = len(rows) == 2959 and len(expected) == 1479
                visible = turn.locator("tbody tr").evaluate_all("rows=>rows.map(row=>Array.from(row.cells, c=>c.textContent))")
                checks["filter_sort_page"] = len(visible) == 10 and all(
                    a[:2] == b[:2] and float(a[2]) == float(b[2]) for a, b in zip(visible, expected[10:20]))
                turn.get_by_label("Previous page").click()
                expect(turn.locator(".position")).to_have_text("Page 1 of 148")
                turn.get_by_text("Reset", exact=True).click()
                expect(turn.locator(".range")).to_contain_text("2,958")
                checks["reset"] = turn.locator("th[aria-sort=none]").count() == 3
                path = "results/" + result["result_id"] + "/csv"
                assert request(second, api, "session", "POST").ok
                checks["isolation"] = request(second, api, path).status == 404 and not request(second, api, "conversation").json()["turns"]
                page.set_viewport_size({"width": 390, "height": 844})
                page.reload()
                expect(page.locator("tbody tr")).to_have_count(10)
                checks["mobile_reload"] = page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                assert request(second, api, "session", "DELETE").ok
            except BaseException:
                for ctx in (first, second):
                    request(ctx, api, "session", "DELETE")
                raise
        page.reload()
        expect(page.locator("#reconnect")).to_be_visible()
        checks["independent_ui"] = first.request.get(url+"/ui/").ok and page.locator("#question").is_disabled()
        with backend():
            try:
                page.locator("#reconnect").click()
                expect(page.locator(".notice")).to_contain_text("expired")
                checks["persisted_history"] = page.locator(".turn").count() == 1
                checks["restart_expiry"] = request(first, api, path).status == 404 and not page.locator("tbody").count()
                page.locator("#clear-chat").click()
                page.locator("#confirm-clear button[value=cancel]").click()
                checks["clear_cancel"] = page.locator(".turn").count() == 1
                clear(page)
                checks["cleared"] = not request(first, api, "conversation").json()["has_session"]
                checks.update(controls(pw, browser, url, api))
            finally:
                if first.cookies():
                    request(first, api, "session", "DELETE")
        checks["no_page_errors"] = not errors
        browser.close()
    return {"evidence": "Chrome DOM, independent Python UI and API processes, synthetic PostgreSQL",
            "checks": checks, "real_llm_calls": 0, "pass": all(checks.values())}


def live_ui():
    ports = dotenv_values(ROOT / "config/services.env")
    url = "http://127.0.0.1:" + ports["UI_PORT"]
    api = "http://127.0.0.1:" + ports["API_PORT"]
    results, jobs = [], []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome", chromium_sandbox=True)
        ctx = browser.new_context(viewport={"width": 1440, "height": 980})
        page = ctx.new_page()
        page.goto(url)
        if not request(ctx, api, "health").json()["fixture"]:
            raise RuntimeError("Local synthetic fixture required")
        try:
            for label, question, target in [
                ("initial", "Show reactive power of INV01 between 10 and 11 PM on 2026-12-27", "SYN_INV01"),
                ("follow_up", "What about INV02?", "SYN_INV02"),
            ]:
                key, ms = send(page, question)
                jobs.append(key)
                turn = page.locator(".turn").last
                size = turn.locator("tbody tr").count()
                if size != 10:
                    results.append({"case": label, "elapsed_ms": ms, "preview": size, "pass": False})
                    break
                turn.get_by_label("Next page").click()
                expect(turn.locator(".position")).to_have_text("Page 2 of 2")
                last = turn.locator("tbody tr").count()
                data = read_csv(page, turn)
                ok = (len(data) == 13 and last == 2 and "12 rows" in turn.locator(".answer").inner_text()
                      and all(r[:2] == [f"2026-12-27T22:{i*5:02d}:00", target] and float(r[3]) == round(-3+i/12, 2)
                              for i, r in enumerate(reversed(data[1:]))))
                results.append({"case": label, "elapsed_ms": ms, "preview": size, "second_page": last, "pass": ok})
            clear(page)
        finally:
            if ctx.cookies():
                request(ctx, api, "session", "DELETE")
            browser.close()
    # Read only usage lines for our random job IDs. Never save job IDs, questions, SQL or data.
    lines = subprocess.run(["journalctl", "--user", "-u", "db-agent-api.service", "-n", "80",
                            "--no-pager", "-o", "cat"], capture_output=True, text=True).stdout
    metrics = []
    for key in jobs:
        m = re.search(r"Completed job "+re.escape(key)+r" calls=(\d+) input=(\d+) output=(\d+) projected_usd=([\d.E+-]+)", lines)
        if m:
            metrics.append(m.groups())
    usage = len(metrics) == len(jobs)
    return {"evidence": "Live Chrome DOM, IFM, synthetic ScadaDB and local session store", "cases": results,
            "real_llm_calls": sum(int(r[0]) for r in metrics) if usage else None,
            "input_tokens": sum(int(r[1]) for r in metrics) if usage else None,
            "output_tokens": sum(int(r[2]) for r in metrics) if usage else None,
            "projected_usd": str(sum(Decimal(r[3]) for r in metrics)) if usage else None,
            "pass": len(results) == 2 and all(row["pass"] for row in results)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Use running local services and IFM")
    report = live_ui() if parser.parse_args().live else evaluate()
    print(json.dumps(report, indent=2))
    raise SystemExit(int(not report["pass"]))
