"""Patch upstream Ozon login to preserve and report multi-step challenges."""
from pathlib import Path

path = Path("/opt/ozon-mcp/src/ozon_mcp/session/transport.py")
source = path.read_text(encoding="utf-8")
start_marker = "    def complete_login(self, code: str) -> bool:\n"
end_marker = "    def signed_in_user(self) -> str | None:\n"
if source.count(start_marker) != 1 or source.count(end_marker) != 1:
    raise SystemExit("Unexpected upstream transport.py layout; refusing to patch")
start = source.index(start_marker)
end = source.index(end_marker, start)
replacement = '''    def complete_login(self, code: str) -> bool:
        """Submit one code and preserve any follow-up Ozon verification screen."""
        with self._lock:
            frame = self._auth_frame()
            frame.evaluate(
                "() => { const el = Array.from(document.querySelectorAll('input'))"
                ".find(x => x.offsetParent !== null && !x.readOnly);"
                " if (el) { el.disabled = false; el.removeAttribute('disabled'); el.focus(); } }"
            )
            digits = re.sub(r"\\D", "", code)
            if not digits:
                raise OzonError("Ozon verification code is empty")
            self._page.keyboard.type(digits, delay=140)
            self._page.wait_for_timeout(1200)

            # Ozon may exchange the phone OTP screen for an email/identity
            # challenge. Never navigate away while any auth frame is present.
            with suppress(Exception):
                for name in ("Подтвердить", "Продолжить", "Войти"):
                    button = frame.get_by_role("button", name=name, exact=False).first
                    if button.is_visible(timeout=500) and button.is_enabled(timeout=500):
                        button.click(timeout=self._browser_ms(0.05))
                        break

            for _ in range(25):
                self._page.wait_for_timeout(1000)
                auth_frames = [
                    item for item in self._page.frames
                    if _is_auth_frame(item.url or "")
                ]
                if not auth_frames:
                    break

            auth_frames = [
                item for item in self._page.frames
                if _is_auth_frame(item.url or "")
            ]
            if auth_frames:
                details = []
                for item in auth_frames:
                    with suppress(Exception):
                        body = str(item.evaluate("() => document.body.innerText") or "")
                        body = " ".join(body.split())
                        # Do not log or return entered codes or account identifiers.
                        body = re.sub(r"\\b\\d{4,8}\\b", "[код]", body)
                        body = re.sub(r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\\.[A-Z]{2,}", "[почта]", body, flags=re.I)
                        if body:
                            details.append(body[:240])
                message = " | ".join(details) or "Ozon оставил окно подтверждения открытым"
                raise OzonError(
                    "OZON_STEP_PENDING: Ozon требует продолжить подтверждение. "
                    + message
                )

            self._page.goto(HOME_URL, wait_until="domcontentloaded", timeout=self._browser_ms())
            self._page.wait_for_timeout(4000)
            signed_in = self._browser_is_signed_in()
            if signed_in:
                self.back_up_profile()
                self._http = None
            self._logging_in = not signed_in
            if not signed_in:
                raise OzonError(
                    "OZON_LOGIN_NOT_CONFIRMED: окно проверки закрылось, "
                    "но Ozon не подтвердил авторизацию cookie сессии"
                )
            return True

'''
path.write_text(source[:start] + replacement + source[end:], encoding="utf-8")
print("Patched complete_login")
