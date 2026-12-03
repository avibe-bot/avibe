# Paste a six-digit account code

The desktop and mobile apps offer **Paste code** below the six cells used for email and authenticator codes. Desktop authenticator enrollment offers the same action below its single input. The shipped frames are under `ui/design/frames/sign-in/code-paste.design.tsx`.

On macOS and Windows, a press in the bundled account page requests a code from the desktop shell. The shell reads plain text, trims surrounding whitespace and returns six ASCII digits, including leading zeros, or no code. Other clipboard contents stay in the native process. A successful read with no code shows an inline hint. A failed read explains how to paste manually. The phone and browser fallback use the browser clipboard API. A new press, an edit, a submission, or leaving the field invalidates a pending result. The ordinary input supports manual paste and system AutoFill.

Each screen owns verification. Sign-in can verify a complete code immediately. Binding a computer and enrolling an authenticator use their existing confirmation buttons. Recovery codes keep their text input.

The website and sign-in email templates are maintained in `avibe-backend`. Device AutoFill and WebView permission prompts require verification on the respective devices.
