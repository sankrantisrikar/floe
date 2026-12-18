import { useEffect, useState } from "react";
import { Json, get, post } from "../api";

// Every schema the table has had, with column ids. Ids never change and are
// never reused, which is why a dropped and re-added column starts empty.

type Props = { ds: string; tick: number; run: (label: string, fn: () => Promise<Json>) => Promise<Json> };

export default function SchemaHistory({ ds, tick, run }: Props) {
  const [s, setS] = useState<Json | null>(null);
  const [steps, setSteps] = useState("");
  const [err, setErr] = useState<string | null>(null);
  useEffect(() => {
    get(`/api/${ds}/schemas`).then(setS).catch((e) => setErr(e.message));
  }, [ds, tick]);
  if (!s) return <section className="panel">{err && <p className="bad-text">{err}</p>}</section>;

  const current = s.schemas.find((x: Json) => x.schema_id === s.current_schema_id);
  const apply = () => {
    // One change per line: "add tip_pct double", "drop zone", "rename a b", "widen n long"
    const parsed = steps
      .split("\n")
      .map((l) => l.trim().split(/\s+/))
      .filter((p) => p[0]);
    run("Change schema", () => post(`/api/${ds}/schema`, { steps: parsed }))
      .then(() => setSteps(""))
      .catch(() => {});
  };

  return (
    <section className="panel" aria-labelledby="schema-title">
      <div className="panel-head">
        <h2 id="schema-title">Schema history</h2>
        <span className="muted">last column id {s.last_column_id}</span>
      </div>
      <table className="cols">
        <thead>
          <tr>
            <th>id</th>
            <th>column</th>
            <th>type</th>
          </tr>
        </thead>
        <tbody>
          {current.fields.map((f: Json) => (
            <tr key={f.id}>
              <td className="num">{f.id}</td>
              <td>
                {f.name}
                {s.partition_spec.some((p: Json) => p.source_id === f.id) && <span className="tag">partition</span>}
              </td>
              <td className="muted">
                {f.type}
                {f.required ? ", required" : ""}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      <ol className="schema-log" reversed>
        {[...s.log].reverse().map((e: Json) => (
          <li key={e.schema_id}>
            <span className="muted">schema {e.schema_id}, v{e.version}</span> {e.changes.join("; ")}
          </li>
        ))}
      </ol>
      <div className="schema-edit">
        <label htmlFor="steps">Change the schema, one step per line</label>
        <textarea
          id="steps"
          rows={2}
          value={steps}
          onChange={(e) => setSteps(e.target.value)}
          placeholder={"add surge double\nrename zone area"}
          spellCheck={false}
        />
        <button className="btn" onClick={apply} disabled={!steps.trim()}>
          Commit schema change
        </button>
      </div>
    </section>
  );
}
