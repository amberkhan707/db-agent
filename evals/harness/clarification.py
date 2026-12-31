"""Offline Chrome check of the reply controls. PostgreSQL and the API are tested separately."""
import json

from playwright.sync_api import expect, sync_playwright

from evals.harness.services import send, workspace


def evaluate():
    checks, errors, requests, turns = {}, [], [], []
    prompt = {"id": "a"*32, "stage": "ground", "slot": "asset", "options": ["INV01", "INV02"]}
    with workspace() as (url, api, _), sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome", chromium_sandbox=True)
        page = browser.new_page()
        page.on("pageerror", lambda exc: errors.append(str(exc)))

        def api_fixture(route):
            req = route.request
            headers = {"Access-Control-Allow-Origin": url, "Access-Control-Allow-Credentials": "true",
                       "Access-Control-Allow-Headers": "content-type, x-db-chat, x-db-agent",
                       "Access-Control-Allow-Methods": "GET, POST, DELETE"}
            path = req.url.split("/api/")[-1]
            if req.method == "OPTIONS":
                route.fulfill(status=204, headers=headers)
                return
            if path == "health":
                data = dict(ready=True, fixture=True, features={"memory": True, "followups": True},
                            idle_seconds=900, retention_days=7)
            elif path == "sessions":
                data = dict(chats=[], current="chat")
            elif path == "conversation":
                data = dict(has_session=True, current="chat", turns=turns, active=None, idle_seconds=900)
            elif path == "queries":
                body = req.post_data_json
                requests.append(body)
                data = dict(id=str(len(requests)), question=body["question"])
                if body["question"] == "Show inverter status":
                    data.update(status="clarification", message="Which asset should I use?", clarification=prompt)
                elif body["question"] == "Show status":
                    data.update(status="clarification", message="Which asset should I use?",
                                clarification={**prompt, "stage": "plan", "options": [], "id": "b"*32})
                else:
                    data.update(status="empty", message="No matching data was available.")
                turns.append(data)
            else:
                raise AssertionError(path)
            route.fulfill(json=data, headers=headers)

        page.route(api + "/api/**", api_fixture)
        page.goto(url)
        send(page, "Show inverter status")
        group = page.locator(".clarification")
        expect(group).to_be_visible()
        checks["options"] = group.locator(".secondary").all_text_contents() == ["INV01", "INV02"]
        page.set_viewport_size({"width": 390, "height": 844})
        page.reload()
        expect(group).to_be_visible()
        checks["reload_mobile"] = page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        group.get_by_text("INV02", exact=True).click()
        expect(group).to_have_count(0)
        checks["selected"] = requests[-1] == {"question": "INV02", "reply_to": prompt["id"]}
        send(page, "Show status")
        send(page, "INV01")
        checks["typed"] = requests[-1] == {"question": "INV01", "reply_to": "b"*32}
        send(page, "Show inverter status")
        group.get_by_text("Ask a new question").click()
        send(page, "List assets")
        checks["independent"] = requests[-1] == {"question": "List assets"}
        checks["no_js_errors"] = not errors
        browser.close()
    return checks


if __name__ == "__main__":
    checks = evaluate()
    print(json.dumps(checks))
    assert all(checks.values())
