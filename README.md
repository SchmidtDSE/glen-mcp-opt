# glen-mcp-opt

An MCP server that lets an LLM turn optimization questions into models and solve them. The LLM writes the model as JSON; the server validates it, classifies it (LP, ILP, MILP, ...), solves it with [HiGHS](https://highs.dev) (or, for packing models such as non-overlapping project areas, the greedy rule that ForSys and Planscape use), and returns results in a form the LLM can explain. Built for [GLEN](https://github.com/boettiger-lab/glen); works with any MCP client.

## Tools

| Tool | Purpose |
|---|---|
| `modeling_guide` | Spec format, expression syntax, SQL data sources, modeling patterns, how to explain results |
| `check_model` | Validate a model: errors to fix, or class, size, solver support, and a readable summary |
| `solve_model` | Solve: status, objective, variable values, binding constraints, duals (LP), gap (on timeout), conflicting constraints (infeasible) |
| `list_solvers` | Available solvers and the model classes they handle |
| `plan_projects` | Non-overlapping project areas from H3 planning units and a score query, as ForSys and Planscape choose them. Areas are rings, or grown toward high scores as in Patchmax. Solved greedily, as the best set (HiGHS), or both compared |

Example spec (choose projects within a budget):

```json
{
  "sets": { "A": ["a1", "a2", "a3"] },
  "params": {
    "cost":    { "index": "A", "values": { "a1": 3, "a2": 5, "a3": 2 } },
    "benefit": { "index": "A", "values": { "a1": 4, "a2": 7, "a3": 2 } },
    "budget": 6
  },
  "variables":   { "x": { "index": "A", "type": "binary" } },
  "objective":   { "sense": "max", "expr": "sum(benefit[a] * x[a] for a in A)" },
  "constraints": { "budget": "sum(cost[a] * x[a] for a in A) <= budget" }
}
```

Expressions are parsed against a whitelist; no code is executed. Sets and params can come from a read-only DuckDB query over S3 Parquet (`{"source": "sql", "query": ...}`), so data rows never pass through the LLM. Full reference: [src/glen_opt/guide.md](src/glen_opt/guide.md).

## Run

```bash
python -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/glen-mcp-opt        # http://localhost:8000/mcp
.venv/bin/pytest
```

Try it from Claude Code:

```bash
claude mcp add --transport http glen-opt http://localhost:8000/mcp
```

Outside the NRP cluster, set `S3_DEFAULT_ENDPOINT=s3-west.nrp-nautilus.io` for SQL sources.

| Variable | Default | |
|---|---|---|
| `PORT` | `8000` | |
| `S3_DEFAULT_ENDPOINT` | `rook-ceph-rgw-nautiluss3.rook` | In-cluster NRP Ceph |
| `MAX_TIME_LIMIT` | `300` | Seconds per solve |
| `MAX_COLS`, `MAX_ROWS` | `500000` | Model size limits |
| `MAX_SET` | `500000` | Members of a `range` set |
| `MAX_SQL_ROWS` | `500000` | Rows per SQL source |
| `MAX_CONCURRENT` | `4` | Calls at once per pod; more are told the server is busy. The deployment sets 2, since its proxy sends each pod one solve |
| `CALL_DEADLINE` | `900` | Seconds before a call's process is killed, past every `time_limit` |
| `DUCKDB_MEMORY_LIMIT`, `DUCKDB_THREADS` | `2GB`, `2` | Per SQL query |
| `DUCKDB_TEMP_DIR`, `DUCKDB_MAX_TEMP` | `$TMPDIR/duckdb`, `2GB` | Where a query spills past its memory limit, and how much |
| `PLAN_OUTPUT_S3` | unset | Where `plan_projects` writes each plan's cells, returning a `draw_sql` that maps them; unset means no file |
| `MCP_AUTH_TOKENS_DIR` | unset | Directory of bearer tokens, one file per caller; unset means no auth |

## Use with GLEN

Add the server after duckdb-mcp in the app's `layers-input.json`:

```json
"mcp_servers": [
  { "url": "https://duckdb-mcp.nrp-nautilus.io/mcp" },
  { "url": "https://glen-opt.nrp-nautilus.io/mcp", "optional": true }
]
```

## Deploy

Pushes to `main` build `ghcr.io/schmidtdse/glen-mcp-opt:main` and `:<commit sha>`. The Deployment pins an image by digest, so a new build goes live only when the manifest names it. To deploy a commit, wait for its build, then put its tag and digest in [k8s/deployment.yaml](k8s/deployment.yaml):

```bash
sha=$(git rev-parse HEAD)
tok=$(curl -s "https://ghcr.io/token?scope=repository:schmidtdse/glen-mcp-opt:pull" | jq -r .token)
curl -sI -H "Authorization: Bearer $tok" \
  -H "Accept: application/vnd.oci.image.index.v1+json, application/vnd.oci.image.manifest.v1+json" \
  "https://ghcr.io/v2/schmidtdse/glen-mcp-opt/manifests/$sha" | grep -i docker-content-digest
# image: ghcr.io/schmidtdse/glen-mcp-opt:<sha>@<digest>
kubectl apply -f k8s/
```

The Service `glen-mcp-opt` points at a proxy ([k8s/proxy.yaml](k8s/proxy.yaml)), the setup of duckdb-mcp. It sends each `solve_model` and `plan_projects` call to an idle server pod, or holds it for up to 5 minutes until one is free, so each solve has a pod and its 64Gi memory limit to itself. Other calls go to the least busy pod. The number of replicas is the number of solves that run at once. Each pod requests 1Gi and idles near 100 MiB, within NRP's exemption for small requests.

## Security

The server runs SQL and models that callers write, so it is contained in several layers:

- **SQL** is one read-only SELECT per source, run in an in-memory DuckDB with its configuration locked. It may read only `s3://` paths, all from the configured endpoint: no local files and no http(s) URLs, so a caller cannot make the server fetch an address of their choosing.
- **Expressions** are parsed against a whitelist and evaluated without `eval`. Powers become floats once they are large, so they overflow instead of running for hours.
- **Resources:** solves stop at `MAX_TIME_LIMIT`, models and sets have size limits, DuckDB has a memory limit, and at most `MAX_CONCURRENT` requests run at once per pod. HAProxy limits each client address to 10 requests a second and 20 connections.
- **Processes:** each call runs in a child process, which returns all its memory when it ends; a large HiGHS solve can grow by a gigabyte a minute (#20). The child is the kernel's first choice when the pod reaches its memory limit, so a solve that runs out of memory fails alone and the server reports it. Children fork from a server that has already imported the package, so a call starts in about 10 ms. A call still running at `CALL_DEADLINE` is killed.
- **Writes:** with `PLAN_OUTPUT_S3` set, `plan_projects` writes each plan's cells, and nothing else, as one parquet file to `public-output`, which accepts anonymous writes and deletes objects after 30 days. The write uses a DuckDB connection of its own; callers' SQL still cannot write anywhere.
- **Network:** [k8s/networkpolicy.yaml](k8s/networkpolicy.yaml) lets only HAProxy and the pods of named apps that call the Service in-cluster reach the proxy, lets only the proxy reach the server pods, and lets the server pods reach only DNS and public addresses (which include NRP's internal Ceph gateway). Only `/mcp` is exposed.
- **Pod:** non-root, read-only root filesystem (only `/tmp`, an `emptyDir` capped at 10Gi, is writable), no privilege escalation, no capabilities and no service account token.

### Token auth

The deployment requires a token, as geo-query does. The tokens are in the Secret `schmidtdse/glen-mcp-opt-tokens`, one key per caller, mounted at `MCP_AUTH_TOKENS_DIR`. The only caller is us-wildfire (formerly forsys-agent, whose name its token keeps), whose nginx adds its token on `/api/mcp-opt`. Without `MCP_AUTH_TOKENS_DIR` the server is open, as it is when run locally. Callers then send `Authorization: Bearer <token>`; `/healthz` stays open for the probes. If the directory is set but holds no tokens, the server refuses to start.

```yaml
          env:
            - name: MCP_AUTH_TOKENS_DIR
              value: /etc/mcp-tokens
          volumeMounts:
            - name: mcp-tokens
              mountPath: /etc/mcp-tokens
              readOnly: true
      volumes:
        - name: mcp-tokens
          secret:
            secretName: glen-mcp-opt-tokens
```

To add a caller, add a key to the Secret and restart the Deployment. The app should send the token from its nginx, so it never reaches the browser.

An app's nginx should call the Service in-cluster, `http://glen-mcp-opt.schmidtdse.svc.cluster.local:8000/mcp`, not the public host. Through HAProxy every visitor of the app arrives from the app pod's one address and shares its limit of 10 requests a second, and each page makes about four requests when it connects, so a few pages loaded at once are refused with 429 (#12). Admit the app's pods with a rule in [k8s/networkpolicy.yaml](k8s/networkpolicy.yaml) naming its namespace and `app` label; NRP drops traffic between namespaces otherwise. The app's nginx then limits each visitor, and the proxy queues solves.

## Evaluate

[eval/problems.json](eval/problems.json) holds plain-language questions with known optimal values. The runner sends each to an LLM through open-llm-proxy, executes its tool calls against this server, and scores the result:

```bash
PROXY_KEY=... .venv/bin/python eval/run_eval.py --models kimi qwen3
```

## License

BSD-3-Clause
