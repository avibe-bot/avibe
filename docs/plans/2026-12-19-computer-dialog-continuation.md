# Continue after a Mac dialog

When an exact Computer Use window is blocked by a dialog, the person who started the task handles the dialog on the Mac. Avibe sends the request and the continuation notice in that person's original conversation. The task stays on the original window and checks its state before it may advance.

The Mac driver is responsible for identifying the blocker and for proving that it has gone away. Only that driver can correlate a dialog window with the original observation, check the same desktop space, and distinguish an absent window from a hidden window. The Controller owns the ninety-second wait and delivery. It accepts only driver evidence associated with the original window and the current Turn. The probe returns only a clearance status and never creates an actionable observation.

The driver adds the blocking window's PID and ID and, when the original target is still on its current Space, that Space ID. These fields are correlation evidence. The Controller pins the wait to the reporting driver connection and sends the evidence back in a private `get_window_state` read with both capture and tree output disabled. Older drivers supply no correlation fields and are never polled. The released tool schema and its packaged snapshot stay compatible.

After two consecutive clear probes at one-second intervals, the Controller reads the original window again. The SDK requires an application-specific readback before the caller can proceed. A denied or unknown readback stops the current step. No continuation runs an action or repeats the action that preceded the dialog.

The acceptance test runs the real JavaScript SDK and Controller with a fake clock and a synthetic Mac driver. It should prove that the original conversation gets one request and one continuation notice, the wait remains read-only, and the only action after dismissal is the caller's next step. It also exercises ambiguous desktop states, denied readback, cancellation, the time limit, older drivers, and evidence redaction. Synthetic driver fixtures avoid system permission dialogs on the development machine.
