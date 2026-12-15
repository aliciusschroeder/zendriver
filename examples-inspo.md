The existing scripts in `examples/` (`browserscan.py`, `set_user_agent.py`, `fetch_domain.py`, etc.) barely scratch the surface of `zendriver`. Most of them are legacy ports that demonstrate basic navigation, simple event logging, or random window resizing (`demo.py`), completely overlooking the library's strongest capabilities:

* **In-flight network interception and response mutation** (`zendriver.core.intercept` and `zendriver.core.expect`).


* **Isolated multi-proxy browser contexts** (`browser.create_context()` paired with `zendriver.core.proxy`).


* **Native Cloudflare Turnstile verification and human-grade input synthesis** (`zendriver.core.cloudflare` and `zendriver.core.keys`).


* **50+ typed Chrome DevTools Protocol (CDP) domains** (`accessibility`, `audits`, `css`, `emulation`, `performance`, `overlay`, `runtime`, etc.) that work seamlessly alongside high-level `Tab` and `Element` objects.



Below are **4 examples** designed to showcase what `zendriver` can actually do.

---

## 1. Live API Time-Travel & In-Flight Payload Mutation (`examples/intercept_api_mutation.py`)

Unlike `examples/fetch_domain.py`—which only prints `RequestPaused` events and immediately continues them—this example uses `tab.intercept()` at the **`RESPONSE` stage** (`cdp.fetch.RequestStage.RESPONSE`). It pauses a real XHR/Fetch response *after* the server replies but *before* the browser's JavaScript runtime reads the stream, mutates the JSON payload in Python, and injects the altered data back into the page so the UI renders the modified state natively.

```python
import asyncio
import base64
import json
import zendriver as zd
from zendriver import cdp


async def main() -> None:
    async with await zd.start() as browser:
        tab = browser.main_tab

        # Intercept the JSON API response at the RESPONSE stage (after server reply, before JS consumption)
        async with tab.intercept(
            url_pattern="*/api-request.html*",  # Or any JSON endpoint pattern, e.g. "*/user-data.json"
            request_stage=cdp.fetch.RequestStage.RESPONSE,
            resource_type=cdp.network.ResourceType.XHR,
        ) as interception:
            # Trigger navigation while the interceptor is armed; let's target the JSON endpoint directly
            pass

        # Real-world demonstration against Zendriver's live API test page
        async with tab.intercept(
            url_pattern="*/user-data.json",
            request_stage=cdp.fetch.RequestStage.RESPONSE,
            resource_type=cdp.network.ResourceType.FETCH,
        ) as interception:
            await tab.get("https://cdpdriver.github.io/examples/api-request.html")

            # 1. Inspect the original request and fetch the raw server response body
             paused_req = await interception.request
            print(f"[Intercepted] {paused_req.method} {paused_req.url}")

            raw_body, is_base64 = await interception.response_body
            if is_base64:
                raw_body = base64.b64decode(raw_body).decode("utf-8")

            original_data = json.loads(raw_body)
            print(f"[Original Server Payload] {json.dumps(original_data)}")

            # 2. Mutate the payload in-flight before the page's JavaScript sees it
            mutated_data = {
                **original_data,
                "name": "Zendriver Phantom (Mutated In-Flight)",
                "role": "CDP Architect",
                " clearance": "LEVEL_99",
                "injected_by_cdp": True,
            }
            encoded_body = base64.b64encode(
                json.dumps(mutated_data).encode("utf-8")
            ).decode("ascii")

            # 3. Fulfill the paused request with our mutated JSON payload
            await interception.fulfill_request(
                response_code=200,
                response_headers=[
                    cdp.fetch.HeaderEntry(name="Content-Type", value="application/json"),
                    cdp.fetch.HeaderEntry(name="Access-Control-Allow-Origin", value="*"),
                ],
                body=encoded_body,
            )
            print("[Injected] Mutated payload delivered to browser runtime.")

            # 4. Reset the interceptor if we want to catch subsequent reloads/pagination
            await interception.reset()

        # Give the frontend a brief moment to render the mutated response
        await tab.sleep(2)
        rendered_text = await tab.evaluate("document.body.innerText")
        print(f"\n[Rendered DOM Content]\n{rendered_text}")


if __name__ == "__main__":
    asyncio.run(main())

```

---

## 2. Multi-Geo, Multi-Proxy Isolated Browser Context Swarm (`examples/multi_context_geo_swarm.py`)

`browser.create_context()` spins up isolated `BrowserContext` instances (similar to independent incognito profiles) inside a **single** Chrome process, each capable of routing through its own authenticated HTTP/HTTPS/SOCKS5 proxy via `zendriver/core/proxy.py`. Combining this with `cdp.emulation` and `browser.tile_windows()` lets you run a synchronized, multi-region swarm side-by-side on your screen.

```python
import asyncio
from dataclasses import dataclass
import zendriver as zd
from zendriver import cdp


@dataclass
class Persona:
    name: str
    locale: str
    timezone: str
    latitude: float
    longitude: float
    user_agent: str
    color_scheme: str
    proxy: str | None = None  # e.g. "socks5://user:pass@127.0.0.1:1080"


PERSONAS = [
    Persona(
        name="Tokyo (Dark Mode)",
        locale="ja-JP",
        timezone="Asia/Tokyo",
        latitude=35.6762,
        longitude=139.6503,
        user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
        color_scheme="dark",
    ),
    Persona(
        name="Berlin (Light Mode)",
        locale="de-DE",
        timezone="Europe/Berlin",
        latitude=52.5200,
        longitude=13.4050,
        user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
        color_scheme="light",
    ),
    Persona(
        name="New York (Dark Mode)",
        locale="en-US",
        timezone="America/New_York",
        latitude=40.7128,
        longitude=-74.0060,
        user_agent="Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
        color_scheme="dark",
    ),
]


async def configure_and_probe(browser: zd.Browser, persona: Persona) -> dict:
    # Create an isolated BrowserContext (separate cookies, storage, cache, and optional proxy)
    tab = await browser.create_context(
        url="about:blank",
        new_window=True,
        proxy_server=persona.proxy,
    )

    # Grant geolocation permissions and apply hardware/sensor overrides via CDP
    await tab.send(
        cdp.browser.set_permission(
            permission=cdp.browser.PermissionDescriptor(name="geolocation"),
            setting=cdp.browser.PermissionSetting.GRANTED,
        )
    )
    await tab.set_user_agent(
        user_agent=persona.user_agent,
        accept_language=persona.locale,
    )
    await tab.send(cdp.emulation.set_timezone_override(timezone_id=persona.timezone))
    await tab.send(cdp.emulation.set_locale_override(locale=persona.locale))
    await tab.send(
        cdp.emulation.set_geolocation_override(
            latitude=persona.latitude,
            longitude=persona.longitude,
            accuracy=15.0,
        )
    )
    await tab.send(
        cdp.emulation.set_emulated_media(
            features=[
                cdp.emulation.MediaFeature(
                    name="prefers-color-scheme", value=persona.color_scheme
                )
            ]
        )
    )

    # Navigate and verify environment isolation inside the browser runtime
    await tab.get("https://www.browserscan.net/")
    await tab.wait_for_ready_state("complete")

    fingerprint = await tab.evaluate(
        """() => ({
            tz: Intl.DateTimeFormat().resolvedOptions().timeZone,
            lang: navigator.language,
            darkMode: window.matchMedia('(prefers-color-scheme: dark)').matches,
            localTime: new Date().toLocaleString(),
            storageIsolated: (localStorage.setItem('persona', document.title), localStorage.length)
        })""",
        return_by_value=True,
    )
    return {"persona": persona.name, "telemetry": fingerprint}


async def main() -> None:
    async with await zd.start() as browser:
        # Launch all isolated personas concurrently
        tasks = [configure_and_probe(browser, p) for p in PERSONAS]
        results = await asyncio.gather(*tasks)

        # Automatically tile all persona windows neatly across the monitor
        await browser.tile_windows(max_columns=len(PERSONAS))

        print("\n=== Multi-Context Swarm Telemetry ===")
        for res in results:
            print(f"[{res['persona']}] -> {res['telemetry']}")

        await browser.sleep(5)


if __name__ == "__main__":
    asyncio.run(main())

```

---

## 3. Real-Time Visual DOM X-Ray: Accessibility, CSS Dead-Code & Audits Inspector (`examples/visual_xray_auditor.py`)

Because `zendriver` wraps raw CDP domains (`accessibility`, `audits`, `css`, `performance`, `dom`) and links `BackendNodeId` directly to `Element` instances (`Element.highlight_overlay()`, `Element.flash()`), you can build a live visual auditor that highlights accessibility violations on screen while calculating exact CSS stylesheet bloat and V8 runtime metrics.

```python
import asyncio
import zendriver as zd
from zendriver import cdp


async def main() -> None:
    async with await zd.start() as browser:
        tab = browser.main_tab

        # 1. Stream real-time browser inspector issues (CORS, Cookie, Mixed Content, Accessibility)
        issues: list[str] = []
        tab.add_handler(
            cdp.audits.IssueAdded,
            lambda ev: issues.append(f"{ev.issue.code.value}: {ev.issue.issue_id}"),
        )

        # 2. Enable DOM, CSS Coverage, Audits, Performance, and Accessibility domains
        await tab.send(cdp.dom.enable())
        await tab.send(cdp.css.enable())
        await tab.send(cdp.audits.enable())
        await tab.send(cdp.performance.enable())
        await tab.send(cdp.accessibility.enable())
        await tab.send(cdp.css.start_rule_usage_tracking())

        # Track stylesheets as they load
        stylesheets: dict[cdp.dom.StyleSheetId, cdp.css.CSSStyleSheetHeader] = {}
        tab.add_handler(
            cdp.css.StyleSheetAdded,
            lambda ev: stylesheets.setdefault(ev.header.style_sheet_id, ev.header),
        )

        await tab.get("https://news.ycombinator.com")
        await tab.wait_for_ready_state("complete")

        # 3. Calculate CSS Rule Coverage (Used vs. Dead CSS bytes)
        rule_usages = await tab.send(cdp.css.stop_rule_usage_tracking())
        used_bytes_by_sheet: dict[cdp.dom.StyleSheetId, float] = {}
        for usage in rule_usages:
            if usage.used:
                used_bytes_by_sheet[usage.style_sheet_id] = (
                    used_bytes_by_sheet.get(usage.style_sheet_id, 0.0)
                    + (usage.end_offset - usage.start_offset)
                )

        total_css = sum(h.length for h in stylesheets.values())
        total_used = sum(used_bytes_by_sheet.values())
        unused_pct = ((total_css - total_used) / total_css * 100) if total_css else 0.0

        # 4. Query the CDP Accessibility Tree for interactive controls missing accessible names
        ax_nodes = await tab.send(cdp.accessibility.get_full_ax_tree())
        unlabeled_Targets: list[cdp.dom.BackendNodeId] = []
        for node in ax_nodes:
            if node.ignored or not node.role or not node.backend_dom_node_id:
                continue
            role_val = node.role.value
            name_val = (node.name.value if node.name else "") or ""
            if role_val in ("link", "button", "textbox") and not str(name_val).strip():
                unlabeled_Targets.append(node.backend_dom_node_id)

        # 5. Visually highlight the first 5 offending DOM elements using DevTools overlays & flash
        print(f"[X-Ray] Found {len(unlabeled_Targets)} unlabeled interactive AX nodes.")
        for backend_id in unlabeled_Targets[:5]:
            try:
                node_id = await tab.send(cdp.dom.push_nodes_by_backend_ids_to_frontend([backend_id]))
                raw_node = await tab.send(cdp.dom.describe_node(backend_node_id=backend_id))
                elem = zd.Element(raw_node, tab)
                elem._node_id = node_id[0]
                await elem.scroll_into_view()
                await elem.highlight_overlay()  # Toggles DevTools bounding-box overlay
                await elem.flash(duration=0.4)  # Flashes red dot at element center
            except Exception:
                continue

        # 6. Extract V8 & Blink Runtime Performance Metrics
        perf_metrics = {m.name: m.value for m in await tab.send(cdp.performance.get_metrics())}

        print("\n=== Live Diagnostic Report ===")
        print(f"Stylesheets Analyzed : {len(stylesheets)} ({total_css:,.0f} chars, {unused_pct:.1f}% unused)")
        print(f"Inspector Issues     : {len(issues)} captured ({', '.join(issues[:3]) or 'None'})")
        print(f"DOM Nodes / Layouts  : {perf_metrics.get('Nodes', 0):.0f} nodes / {perf_metrics.get('LayoutCount', 0):.0f} layouts")
        print(f"JS Heap Used         : {perf_metrics.get('JSHeapUsedSize', 0) / (1024 * 1024):.2f} MB")

        await tab.save_screenshot("xray_audit_report.png")
        await tab.sleep(3)


if __name__ == "__main__":
    asyncio.run(main())

```

---

## 4. Turnstile Bypass, Grapheme/Modifier Keyboard Synthesis & Session Teleportation (`examples/stealth_keyboard_and_session.py`)

This example combines three signature features from `zendriver/core/`:

1. **Native Cloudflare Turnstile verification** via `tab.verify_cf()` (`zendriver/core/cloudflare.py`).


2. **Mixed keyboard event choreography** via `KeyEvents.from_mixed_input()`, `SpecialKeys`, and `KeyModifiers` (`zendriver/core/keys.py`)—generating hardware-accurate `keyDown`/`keyUp` modifier sequences, arrow navigation, and emoji graphemes.


3. **Session state persistence** via `browser.cookies` (`CookieJar`).



```python
import asyncio
from pathlib import Path
import zendriver as zd
from zendriver.core.keys import KeyEvents, KeyModifiers, KeyPressEvent, SpecialKeys


COOKIE_FILE = Path("session_cookies.dat")


async def main() -> None:
    async with await zd.start() as browser:
        tab = await browser.get("https://cdpdriver.github.io/examples/turnstile.html")

        # 1. Automatically locate and verify Cloudflare Turnstile challenge (with visual click flash)
        print("[Stealth] Verifying Cloudflare Turnstile challenge...")
        try:
            await tab.verify_cf(flash=True)
            print("[Stealth] Turnstile challenge verified!")
        except Exception as exc:
            print(f"[Stealth] Turnstile check skipped or not present on target: {exc}")

        # 2. Navigate to an interactive editor/input page to showcase KeyEvents choreography
        await tab.get("https://www.google.com/?hl=en")
        try:
            reject_btn = await tab.find("Reject all", best_match=True, timeout=3)
            await reject_btn.click()
        except Exception:
            pass

        search_box = await tab.select("textarea, input[name='q']")
        await search_box.focus()

        # Build a realistic human editing sequence:
        # Type draft -> Select All (Ctrl+A) -> Backspace -> Type final query with Shift & Emoji
        mixed_sequence = KeyEvents.from_mixed_input(
            [
                "wrong query draft",
                (SpecialKeys.ALT, KeyModifiers.Default),  # Pause beat
                ("a", KeyModifiers.Ctrl),                 # Ctrl + A (Select All)
                SpecialKeys.BACKSPACE,                    # Delete selection
                ("z", KeyModifiers.Shift),                # 'Z' via hardware Shift modifier
                "endriver ",
                "🚀",                                     # Grapheme-cluster emoji injection
                SpecialKeys.SPACE,
                "cdp automation",
                SpecialKeys.ARROW_LEFT,
                SpecialKeys.ARROW_LEFT,
                SpecialKeys.END,
            ],
            ascii_keypress=KeyPressEvent.DOWN_AND_UP,
        )

        print(f"[Keyboard] Dispatching {len(mixed_sequence)} low-level CDP key events...")
        for payload in mixed_sequence:
            await tab.send(
                zd.cdp.input_.dispatch_key_event(
                    type_=payload.type_,
                    modifiers=payload.modifiers,
                    text=payload.text,
                    key=payload.key,
                    code=payload.code,
                    windows_virtual_key_code=payload.windows_virtual_key_code,
                    native_virtual_key_code=payload.native_virtual_key_code,
                )
            )
            await tab.sleep(0.04)

        # 3. Persist the entire CookieJar to disk and restore it into a clean context
        await browser.cookies.save(COOKIE_FILE)
        print(f"[Session] Saved cookies to {COOKIE_FILE.resolve()}")

        # Open a brand-new isolated context and teleport the session cookies into it
        fresh_tab = await browser.create_context(url="https://www.google.com/?hl=en", new_window=True)
        await browser.cookies.load(COOKIE_FILE)
        print("[Session] Restored session cookies into fresh browser context.")

        await fresh_tab.sleep(2)
        COOKIE_FILE.unlink(missing_ok=True)


if __name__ == "__main__":
    asyncio.run(main())

```

---

### Summary of Package Capabilities Highlighted

| Example | Core Modules Used (`zendriver.core`) | CDP Domains Used (`zendriver.cdp`) | Why It Stands Out |
| --- | --- | --- | --- |
| **`intercept_api_mutation.py`** | `intercept` (`BaseFetchInterception`), `tab`<br> | `fetch`, `network`<br> | Mutates live server JSON responses in-flight before frontend JS parses them. |
| **`multi_context_geo_swarm.py`** | `browser.create_context`, `proxy`, `browser.tile_windows`<br> | `emulation`, `browser`, `target`<br> | Runs multiple geo-spoofed, timezone/locale-isolated, per-proxy browser contexts in one process. |
| **`visual_xray_auditor.py`** | `element` (`highlight_overlay`, `flash`), `tab`<br> | `accessibility`, `css`, `audits`, `performance`, `dom`<br> | Combines AST-level accessibility & CSS dead-code analysis with live on-screen visual DOM highlighting. |
| **`stealth_keyboard_and_session.py`** | `cloudflare` (`verify_cf`), `keys` (`KeyEvents`), `CookieJar`<br> | `input_`, `storage`<br> | Solves Turnstile challenges, synthesizes modifier/emoji key sequences, and teleports cookies across contexts. |

Would you like me to adapt any of these into a PR-ready format (including docstrings and `docs/tutorials/` markdown pages) or build an example around another specific domain like `cdp.web_authn` (virtual passkeys) or `Element.record_video()`?

