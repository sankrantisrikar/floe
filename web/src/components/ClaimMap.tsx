import type { Json } from "../api";

// Who claimed which version. A commit is a claim on the next version number,
// and the store grants each number once: so every column has exactly one filled
// cell, whatever the writers do. Hollow cells are claims that lost.

export default function ClaimMap({ events, writers, base }: { events: Json[]; writers: string[]; base: number }) {
  const cell = new Map<string, "won" | "lost">();
  let last = base;
  for (const e of events) {
    if (e.kind !== "commit.success" && e.kind !== "commit.conflict") continue;
    last = Math.max(last, e.version);
    cell.set(`${e.writer}/${e.version}`, e.kind === "commit.success" ? "won" : "lost");
  }
  const versions = Array.from({ length: last - base }, (_, i) => base + 1 + i);
  if (!versions.length) return null;
  const wide = versions.length <= 6;

  return (
    <figure className="claims">
      <div className="scroll" tabIndex={0} role="region" aria-label="Claims per writer and version">
        <table className={wide ? "claim-map wide" : "claim-map"}>
          <thead>
            <tr>
              <th scope="col">version</th>
              {versions.map((v) => (
                <th key={v} scope="col">
                  {v}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {writers.map((w) => (
              <tr key={w}>
                <th scope="row">{w}</th>
                {versions.map((v) => {
                  const c = cell.get(`${w}/${v}`);
                  return (
                    <td key={v}>
                      {c && (
                        <span className={`claim ${c}`} title={`${w} ${c} version ${v}`}>
                          {wide ? c : <span className="sr-only">{c}</span>}
                        </span>
                      )}
                    </td>
                  );
                })}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <figcaption className="legend">
        <span>
          <i className="claim won" aria-hidden="true" /> claimed the version
        </span>
        <span>
          <i className="claim lost" aria-hidden="true" /> tried and lost
        </span>
        <span>Each version has exactly one winner.</span>
      </figcaption>
    </figure>
  );
}
