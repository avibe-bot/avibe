# Task and Watch routing after rc20

What a Turn heard does not tell us what a new Task or Watch is about. Neither creation nor dispatch selects a topic from those inputs. Old `wake_topic_id` fields on definitions and Runs stay on disk but no longer control admission, manual runs or failure reports. No new option or migration.

The privacy boundary is a Delivery, not a Run. A private Delivery still queued at the update has a `topic:` id. Do not batch it with a public input. Its end stays in the partner's memory, shown neither in the topic nor in main chat. The Run retains its terminal status, not the private output or diagnostic. Skip its failure report instead of replaying it into a shared Session.

Checks:
- Create from a Turn with only one topic. The old creation helper inferred that topic without an explicit destination.
- Submit stored rc20 metadata with the switch on and a valid partner. The old Run lookup would change the room or priority. A new failure report must not inherit the mark either.
- Start instead from the rc20 queued Delivery shape. Exercise the FIFO boundary, restart and periodic recovery, including a failed end with a private diagnostic. A new unbound Run cannot reach this upgrade case.
