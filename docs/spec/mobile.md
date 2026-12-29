# Owner control panel

The panel is a private web page for one owner. It is built for a phone and
widens to three panes at 960 CSS pixels. The core serves it at `/panel/` on the
[owner listener](access.md) and nowhere else. It has no build step and loads
nothing from another site.

Run `uv run --locked --extra core pytest -q tests/test_mobile.py` for the
server rules. Run `uv run --locked --extra core python scripts/check_mobile.py`
for the page itself, in a phone-sized Chromium with synthetic data. If no
browser is found, run `uv run --locked playwright install chromium` first.

## Sign-in and requests

| ID | Behavior | Verification |
| --- | --- | --- |
| PANEL-1 | Redirect `/` and `/panel` to `/panel/`, and `/panel/` to `/panel/sign-in` without a valid session. Never put the owner token, the session or task data in the page source. The worker listener has none of these routes. | [test_page_needs_session](../../tests/test_mobile.py) |
| PANEL-2 | Send a CSP that allows only scripts, styles, images and requests from the core itself, with no inline script or style, no framing and Trusted Types with no policy. Disable caching, sniffing and cross-origin reads. Refer to no external asset. | [test_strict_policy, test_assets_are_local_and_inert](../../tests/test_mobile.py) |
| PANEL-3 | Exchange the owner token, posted by a plain form, for a signed `__Host-` cookie that is HttpOnly, Secure and SameSite=Strict and ends after 7 days. It survives a core restart. Signing out deletes it from that browser. A new owner token ends every session. Refuse a wrong or repeated token (401), a form over 8 KiB (413) and another origin (403). | [test_sign_in_cookie, test_sign_in_refused, test_session_lifetime, test_sign_out](../../tests/test_mobile.py) |
| PANEL-4 | When [private access](access.md) is configured, also require the owner's Tailscale identity on every panel request, including sign-in. | [test_private_access_needs_identity](../../tests/test_mobile.py) |
| PANEL-5 | `/panel/api/` forwards only the task list, events, worker reports, files, spend, repositories and their status, submit, cancel, extend and continue to the owner API, which applies its usual rules. Other paths return 404. The cookie does not authorize the owner API directly, and the token does not authorize the panel. | [test_adapter_routes, test_worker_file_is_attachment](../../tests/test_mobile.py) |
| PANEL-6 | Refuse a write (403) unless its Origin is the host the browser used and it carries the CSRF token of the same session. | [test_forged_write_refused, test_csrf_belongs_to_session](../../tests/test_mobile.py) |
| PANEL-7 | Require a UUID on each write. While this core process runs, the same ID never runs twice (409 if it comes with a different request), and a write finishes even if the phone disconnects. `/panel/api/writes/{id}` reports that it is running (202), its result, or 404. Keep the last 256 results. | [test_write_runs_once, test_lost_reply_still_finishes, test_finished_writes_are_bounded](../../tests/test_mobile.py) |

## Page

The browser check covers these rules. The linked tests cover the parts that
need no browser.

| ID | Behavior | Verification |
| --- | --- | --- |
| PANEL-8 | Insert names, logs, reasons, worker reports, file names and file contents as text, also after a refresh. Make only a GitHub pull request link in the task's own repository clickable. | [test_assets_are_local_and_inert](../../tests/test_mobile.py), [browser check](../../scripts/check_mobile.py) |
| PANEL-9 | Group tasks by repository with active work first among the loaded rows. Load the newest 25 at first and older ones on request. Show number, name, state, active time, spend, branch and latest log. A task shows its limits, activity, files and refusal reason, and only the actions the core lists for it. Open the activity at its newest entry. Hide Cancel once it is cancelled. Say when the agent gets an [upload](files.md) and that the repository's code and the model may see it. Warn in color at 80% of a limit. | [test_actions](../../tests/test_owner_index.py), [browser check](../../scripts/check_mobile.py) |
| PANEL-10 | Keep the input when a write fails, and reopen a form that was closed too early to show its result. If a reply is lost or cut off, look up the write's result before offering to send it again, and lock the form until the result is known. A lookup that fails or is refused decides nothing. If the core restarted, look for a matching new task or extension and let the owner decide. Warn before leaving the page with an unfinished form. A phone that discards the tab still loses it, so check the task list first. | [test_write_runs_once](../../tests/test_mobile.py), [browser check](../../scripts/check_mobile.py) |
| PANEL-11 | After two failed polls hide tasks, spend and actions, and offer Retry. If the core refuses a poll because of the Tailscale identity, say so instead. Recover without losing an open form. When the session ends, return to the sign-in page, or stay and offer it in a new tab while a form holds unsent input or an unknown result. The owner can also discard that form. | [test_session_lifetime](../../tests/test_mobile.py), [browser check](../../scripts/check_mobile.py) |
| PANEL-12 | Show the [worker's reports](activity.md) in the activity, each after the step it belongs to: an edit after the last `editing` log, a test after the last `testing` log, or last, below later entries too, without one. Reports carry no time, so show none. Label each "Reported by worker" and point to the GitHub draft for review. Color added and removed lines and keep their + and - signs. Start collapsed on a phone and open on a wide screen, and keep the owner's choice while polling. Say when a report was cut off or not kept, or when reports have expired. | [test_activity](../../tests/test_activity.py), [browser check](../../scripts/check_mobile.py) |
| PANEL-13 | Above the tasks, say until when the repository check counts, why the repository is paused, or that GitHub access is stopped. | [test_adapter_routes](../../tests/test_mobile.py), [browser check](../../scripts/check_mobile.py) |

## Why sign-in works this way

The core already has an owner token and a private Tailscale route. A browser
cannot add the token to requests without a script holding it, and a Tailscale
login alone would drop the second check that [ACCESS-3](access.md) requires. So
the owner pastes the token once, or lets the phone's password manager fill it
in, and the browser then holds only a cookie that scripts cannot read.

- The cookie is signed with the owner token instead of stored, which needs no
  schema change. Its cost is that a copied cookie works until it expires or the
  token is replaced. HttpOnly and the Tailscale check limit who can copy or
  use one.
- Browsers share cookies between ports of one host. After signing in at
  `127.0.0.1`, another local web server opened in the same browser receives the
  cookie and could replay it. Open only trusted local servers in that browser.
- SameSite alone does not stop other machines in the same tailnet, because
  they count as the same site. The Origin and CSRF checks do.
- A link from another app opens the sign-in page even with a valid session,
  because of SameSite=Strict. The page links back to the panel.
- Safari refuses this cookie on plain `http://127.0.0.1`. On the core's own
  computer, use Chrome or Firefox. A phone always uses HTTPS.

The page never acknowledges a [delivery](tasks.md). It keeps nothing itself,
and the draft link stays in the task list.
