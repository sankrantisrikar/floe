import { useState } from "react";
import { Json, REPLAY, Run, plural, post, useGet } from "../api";
import { Loading, Problem } from "./bits";

// Every schema the table has had. Column ids never change and are never
// reused, which is why a dropped and re-added column starts empty.

export default function SchemaPanel({ ds, viewedSchema, tick, run, busy }: { ds: string; viewedSchema: number | null; tick: number; run: Run; busy: boolean }) {
  const { data: s, error } = useGet(`/api/${ds}/schemas`, tick);
  const [steps, setSteps] = useState("");
  if (error) return <Problem>{error}</Problem>;
  if (!s) return <Loading>Reading schemas</Loading>;
  const id = viewedSchema ?? s.current_schema_id;
  const shown = s.schemas.find((x: Json) => x.schema_id === id);
  // One change per line: "add tip_pct double", "drop zone", "rename a b", "widen n long"
  const apply = () =>
    run("Changing the schema", () =>
      post(`/api/${ds}/schema`, { steps: steps.split("\n").map((l) => l.trim().split(/\s+/)).filter((p) => p[0]) }),
    )
      .then(() => setSteps(""))
      .catch(() => {});

  return (
    <>
      <section aria-labelledby="cols-title">
        <div className="section-head">
          <h3 id="cols-title">
            Schema {id}
            {id === s.current_schema_id ? ", current" : ", as of the opened commit"}
          </h3>
          <span className="muted">{plural(shown.fields.length, "column")}</span>
        </div>
        <div className="scroll">
          <table className="data">
            <thead>
              <tr>
                <th scope="col">id</th>
                <th scope="col">name</th>
                <th scope="col">type</th>
                <th scope="col">partitioned by</th>
              </tr>
            </thead>
            <tbody>
              {shown.fields.map((f: Json) => (
                <tr key={f.id}>
                  <td className="num">{f.id}</td>
                  <td>{f.name}</td>
                  <td>
                    {f.type}
                    {f.required ? ", required" : ""}
                  </td>
                  <td>{s.partition_spec.filter((p: Json) => p.source_id === f.id).map((p: Json) => p.transform).join(", ")}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>
      <section aria-labelledby="hist-title">
        <h3 id="hist-title">History</h3>
        <ol className="schema-log">
          {[...s.log].reverse().map((e: Json) => (
            <li key={e.schema_id}>
              <span className="muted">
                v{e.version}, schema {e.schema_id}
              </span>
              <span>{e.changes.join("; ")}</span>
            </li>
          ))}
        </ol>
      </section>
      {!REPLAY && (
        <section className="schema-edit">
          <label htmlFor="steps">Change the schema, one step per line</label>
          <textarea id="steps" rows={2} value={steps} onChange={(e) => setSteps(e.target.value)} placeholder={"add surge double\nrename zone area"} spellCheck={false} />
          <button className="btn" onClick={apply} disabled={busy || !steps.trim()}>
            Commit schema change
          </button>
        </section>
      )}
    </>
  );
}
