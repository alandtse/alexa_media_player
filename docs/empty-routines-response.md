# Empty routine discovery responses

Some authenticated `amazon.de` accounts without user-created routines return
HTTP 200 with an empty body from `/api/behaviors/v2/automations`. An empty body
alone does not prove that the account has no routines.

Routine button discovery and execution preserve valid REST lists. Only when
the REST response is empty and successful on `amazon.de`, they make an additional
read-only GraphQL query. Discovery returns an empty list only when that query
succeeds without GraphQL errors and explicitly returns `items: []` with
`nextToken: null`.

Nonempty, paginated, incomplete or malformed confirmations remain failed reads.
HTTP failures and authentication/transport exceptions are not converted into
empty lists. The existing caller timeout bounds both requests, authentication
failures still request reauthentication, and discovery failures still preserve
the independently discovered Echo restart buttons.

The confirmation is deliberately limited to `amazon.de`, where this behavior
was observed. It does not retrieve or execute routines through GraphQL and
does not infer absence on other Amazon sites. This fallback does not fix an
expired login session. See issue #3809 for the reported response details.
