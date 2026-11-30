# Relay forwarding switch (1.6.8)

The authenticated status API advertises `activation-v1` and an `enabled` boolean.
PRO uses `PUT /v1/activation/<32 lowercase hex operation ID>` with
`{"enabled": false}` or `{"enabled": true}` and the status revision in `If-Match`.
`GET` on the same operation ID reads its durable result. The control API and
authenticated updater remain available while forwarding is disabled.

Disabling closes TCP and UDP listeners and active sessions, releases session
reservations, expires diagnostic measurements, and stops private QUIC workers.
Saved routes, listener ports, ingress credentials and private generations remain
unchanged. Inventory reports these routes and private transports as `disabled`.
New forwarding resources cannot be created until the Agent is enabled again.

Enabling restores the saved listeners and private workers. It acknowledges
success only after every native private worker reports `listening`; failure
closes any listeners already restored and leaves forwarding disabled.

`routes.json` atomically persists the desired state, inventory, revision and up
to 128 operation receipts. Existing inventories without activation fields default
to enabled. A pending operation is written with forwarding disabled before any
socket changes. An interrupted operation recovers as failed and disabled after
restart. Installer re-execution and the updater preserve this state file.

Receipts contain the operation ID, requested `enabled`, `observed_enabled`,
`state` (`pending`, `applied`, `failed`), and `revision`. Repeating the same ID and
request returns the receipt without applying it again. Changing the request for
an existing ID or using a stale revision for a new ID is rejected. Old commands
whose receipts have expired remain fenced by their original revision.

CI covers real TCP/UDP socket retirement, live TCP traffic before and after the
switch, native child-process shutdown/restoration, lost-acknowledgement readback,
failure recovery and preserved credentials. Linux installer tests disable a live
route, reinstall the Agent, confirm it remains disabled, then restore traffic.
