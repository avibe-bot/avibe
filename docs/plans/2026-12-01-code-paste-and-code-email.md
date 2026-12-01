# Paste a six-digit account code

The desktop and mobile apps offer **Paste code** below the six cells used for email and authenticator codes. Desktop authenticator enrollment offers the same action below its single input. The shipped frames are under `ui/design/frames/sign-in/code-paste.design.tsx`.

A press reads the clipboard through the browser. Only six ASCII digits replace the current field, including any leading zeros. A blocked read leaves the field editable and explains how to paste manually. A pending read expires if the person edits or leaves the field. The ordinary input supports manual paste and system AutoFill.

Each screen owns verification. Sign-in can verify a complete code immediately. Binding a computer and enrolling an authenticator use their existing confirmation buttons. Recovery codes keep their text input.

The website and sign-in email templates are maintained in `avibe-backend`. Device AutoFill and WebView permission prompts require verification on the respective devices.
