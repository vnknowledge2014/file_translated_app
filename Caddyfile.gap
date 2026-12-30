# Hardened Strict Zero-MCP edge proxy inside the shared `gap` Compose pod (`network_mode: "service:gap"`).
#
# Upstream `gap serve` binds ONLY `127.0.0.1:18080` inside this pod network namespace and is
# therefore unreachable from the host or other Docker containers without passing through this
# Caddy guard inside an explicit `route` block:
#   1. Inspects raw `{http.request.orig_uri}` (path before `?`), `{http.request.orig_uri.path}`,
#      and normalized `{http.request.uri.path}`.
#   2. Blocks any `/mcp*` variant (including ASCII control chars `%00-%1f`, `%7f`, and encoded
#      delimiters `%23`, `%3f`, `%2c`, `%3a`) with `404 GAP_ZERO_MCP_POLICY`.
#   3. Blocks traversal / control / delimiter evasions with `404 GAP_INVALID_PATH`.
#   4. Enforces strict default-deny allow-listing for GAP v2.2.0 routes only (including query strings
#      on `/tasks`, `/ag-ui`, `/agui`, `/gap/ngc/v1`, and opt-in `/a2a/v1/fleet/runtime`) before stripping all spoofed OPS-056 +
#      forwarding/internal auth headers and reverse-proxying to `127.0.0.1:18080`.

(strip_ops056) {
	header_up X-Forwarded-For {remote_host}
	header_up X-Real-IP {remote_host}
	header_up -Forwarded
	header_up -X-GAP-Connector-Auth
	header_up -X_GAP_Connector_Auth
	header_up -X-GAP-Tenant-Id
	header_up -X_GAP_Tenant_Id
	header_up -X-Client-Cert-Verified
	header_up -X_Client_Cert_Verified
	header_up -Transport-Origin
	header_up -Transport_Origin
	header_up -X-Transport-Origin
	header_up -X_Transport_Origin
	header_up -Gap-Transport-Origin
	header_up -Gap_Transport_Origin
	header_up -X-Gap-Transport-Origin
	header_up -X_Gap_Transport_Origin
	header_up -Transport-Uid
	header_up -Transport_Uid
	header_up -X-Transport-Uid
	header_up -X_Transport_Uid
	header_up -Gap-Transport-Uid
	header_up -Gap_Transport_Uid
	header_up -X-Gap-Transport-Uid
	header_up -X_Gap_Transport_Uid
	header_up -Transport-Fingerprint
	header_up -Transport_Fingerprint
	header_up -X-Transport-Fingerprint
	header_up -X_Transport_Fingerprint
	header_up -Gap-Transport-Fingerprint
	header_up -Gap_Transport_Fingerprint
	header_up -X-Gap-Transport-Fingerprint
	header_up -X_Gap_Transport_Fingerprint
	header_up -Peer-Uid
	header_up -Peer_Uid
}

:8080 {
	route {
		@blocked_mcp {
			expression {http.request.orig_uri}.matches("(?i)^[^?]*(?:^|/|%2f)(?:\\./|%2e/)*(?:%6d|%4d|m)(?:%63|%43|c)(?:%70|%50|p)(?:/|%2f|$|\\?|;|%3b|%0[0-9a-f]|%1[0-9a-f]|%7f|\\x00|%20| |\\\\\\\\|%5c|%23|%3f|%2c|%3a|:|\\.|_|-)") || {http.request.orig_uri.path}.matches("(?i)(?:^|/|%2f)(?:\\./|%2e/)*(?:%6d|%4d|m)(?:%63|%43|c)(?:%70|%50|p)(?:/|%2f|$|;|%3b|%0[0-9a-f]|%1[0-9a-f]|%7f|[\\x00-\\x1f\\x7f]|%20| |\\\\\\\\|%5c|%23|%3f|%2c|%3a|:|\\.|_|-)") || {http.request.uri.path}.matches("(?i)(?:^|/|%2f)(?:\\./|%2e/)*(?:%6d|%4d|m)(?:%63|%43|c)(?:%70|%50|p)(?:/|%2f|$|;|%3b|%0[0-9a-f]|%1[0-9a-f]|%7f|[\\x00-\\x1f\\x7f]|%20| |\\\\\\\\|%5c|%23|%3f|%2c|%3a|:|\\.|_|-)")
		}
		handle @blocked_mcp {
			header Content-Type application/json
			header X-GAP-Zero-MCP enforced
			respond `{"error":{"code":"GAP_ZERO_MCP_POLICY","message":"MCP endpoints (/mcp) are disabled under InfiTrans Strict Zero-MCP policy"}}` 404
		}

		@blocked_traversal {
			expression {http.request.orig_uri}.matches("(?i)^[^?]*(?:\\.\\.|%2e|%0[0-9a-f]|%1[0-9a-f]|%7f|\\x00|%20| |\\\\\\\\|%5c|//|;|%3b|%23|%3f|%2c|%3a)") || {http.request.orig_uri.path}.matches("(?i)(?:\\.\\.|%2e|%0[0-9a-f]|%1[0-9a-f]|%7f|[\\x00-\\x1f\\x7f]|%20| |\\\\\\\\|%5c|//|;|%3b|%23|%3f)") || {http.request.uri.path}.matches("(?i)(?:\\.\\.|%2e|%0[0-9a-f]|%1[0-9a-f]|%7f|[\\x00-\\x1f\\x7f]|%20| |\\\\\\\\|%5c|//|;|%3b|%23|%3f)")
		}
		handle @blocked_traversal {
			header Content-Type application/json
			header X-GAP-Zero-MCP enforced
			respond `{"error":{"code":"GAP_INVALID_PATH","message":"disallowed or malformed request path"}}` 404
		}

		@allowed_gap {
			expression {http.request.orig_uri.path}.matches("^(/graphql(/stream)?|/a2a(/v1/fleet/runtime)?|/message:(send|stream)|/tasks($|/.*)|/ag-ui($|/.*)|/agui($|/.*)|/gap/ngc/v1($|/.*)|/gap\\.ngc\\.v1\\.[^/]+(/[^/]+)?|/\\.well-known/[^/]+|/healthz|/readyz)$") && {http.request.uri.path}.matches("^(/graphql(/stream)?|/a2a(/v1/fleet/runtime)?|/message:(send|stream)|/tasks($|/.*)|/ag-ui($|/.*)|/agui($|/.*)|/gap/ngc/v1($|/.*)|/gap\\.ngc\\.v1\\.[^/]+(/[^/]+)?|/\\.well-known/[^/]+|/healthz|/readyz)$") && {http.request.orig_uri}.matches("^(/graphql(/stream)?|/a2a(/v1/fleet/runtime)?|/message:(send|stream)|/tasks(/[^?]*)?|/ag-ui(/[^?]*)?|/agui(/[^?]*)?|/gap/ngc/v1(/[^?]*)?|/gap\\.ngc\\.v1\\.[^/?]+(/[^/?]+)?|/\\.well-known/[^/?]+|/healthz|/readyz)(\\?.*)?$")
		}
		handle @allowed_gap {
			reverse_proxy 127.0.0.1:18080 {
				flush_interval -1
				import strip_ops056
			}
		}

		header Content-Type application/json
		header X-GAP-Zero-MCP enforced
		respond `{"error":{"code":"GAP_ROUTE_NOT_FOUND","message":"route is not exposed by InfiTrans GAP v2.2.0 policy"}}` 404
	}
}
