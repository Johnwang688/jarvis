import { useEffect, useRef, useState } from "react";
import { apiFetch } from "../../api";
import { span } from "../../Status";
import { focusAfterSwap } from "../paneFocus";

interface Skill {
  name: string;
  description: string;
  uses: number;
  last_used: number | null;
  status: "active" | "stale" | "pinned" | "locked";
}

function record(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isSkill(value: unknown): value is Skill {
  if (!record(value)) return false;
  const { name, description, uses, last_used, status } = value;
  return typeof name === "string" && typeof description === "string"
    && typeof uses === "number" && Number.isInteger(uses) && uses >= 0
    && (last_used === null || (typeof last_used === "number" && Number.isFinite(last_used)))
    && (status === "active" || status === "stale" || status === "pinned" || status === "locked");
}

async function requestSkills(signal: AbortSignal, name?: string): Promise<unknown> {
  const response = await apiFetch(name === undefined ? "skills" : "skillsRead", {
    signal, cache: "no-store", redirect: "error",
    ...(name !== undefined && {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ name }),
    }),
  });
  const value: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    const fallback = name === undefined ? "Skills are unavailable." : "Could not read this skill.";
    throw new Error(record(value) && typeof value.error === "string" && value.error ? value.error : fallback);
  }
  return value;
}

export function SkillsView() {
  const [skills, setSkills] = useState<Skill[] | null>(null);
  const [listError, setListError] = useState("");
  const [selected, setSelected] = useState<string | null>(null);
  // A narrow view shows the list or the skill, one at a time; a wide view shows both and ignores this.
  const [pane, setPane] = useState<"list" | "detail">("list");
  const [text, setText] = useState<string | null>(null);
  const [readError, setReadError] = useState("");
  const readRequest = useRef<AbortController | null>(null);

  useEffect(() => {
    const request = new AbortController();
    const { signal } = request;
    void requestSkills(signal).then((value) => {
      if (signal.aborted) return;
      if (!record(value) || !Array.isArray(value.skills) || !value.skills.every(isSkill)) {
        throw new Error("Could not read the skills list.");
      }
      setSkills(value.skills);
    }).catch((error: unknown) => {
      if (!signal.aborted) setListError(error instanceof Error && error.message ? error.message : "Skills are unavailable.");
    });
    return () => {
      request.abort();
      readRequest.current?.abort();
    };
  }, []);

  async function selectSkill(name: string) {
    readRequest.current?.abort();
    const request = new AbortController();
    readRequest.current = request;
    setSelected(name);
    setPane("detail");
    focusAfterSwap(document, '[data-panel="skills"] .library-back');
    setText(null);
    setReadError("");
    try {
      const value = await requestSkills(request.signal, name);
      if (request.signal.aborted) return;
      if (!record(value) || value.name !== name || typeof value.text !== "string") {
        throw new Error("Could not read this skill.");
      }
      setText(value.text);
    } catch (error) {
      if (!request.signal.aborted) {
        setReadError(error instanceof Error && error.message ? error.message : "Could not read this skill.");
      }
    }
  }

  const maxUses = (skills ?? []).reduce((max, skill) => Math.max(max, skill.uses), 1);
  const now = Date.now() / 1000;

  return (
    <section className="library-view" data-panel="skills" data-pane={selected ? pane : "list"} aria-labelledby="panel-skills">
      <div className="agent-panel library-column library-list">
        <h2 className="library-heading" id="panel-skills">Skills</h2>
        {listError && <p className="load-error" role="status">{listError}</p>}
        {!skills && !listError && <p role="status">Loading skills…</p>}
        {skills?.length === 0 && <p>No skills yet.</p>}
        {skills?.map((skill) => (
          <button key={skill.name} type="button" className="library-card" data-skill={skill.name}
            data-status={skill.status} aria-pressed={selected === skill.name} onClick={() => void selectSkill(skill.name)}>
            <span className="library-row"><span className="library-name">{skill.name}</span>
              <span className="library-muted skill-uses">{skill.uses} {skill.uses === 1 ? "use" : "uses"}</span></span>
            <span className="library-muted library-summary">{skill.description}</span>
            <meter className="skill-meter" max={maxUses} value={skill.uses} aria-hidden="true" />
            <span className="library-row"><span className="library-muted">
              {skill.last_used === null ? "never used" : `last used ${span(now - skill.last_used)} ago`}
            </span>{skill.status !== "active" && <span className="library-tag">{skill.status}</span>}</span>
          </button>
        ))}
      </div>
      <div className="agent-panel library-column library-detail" role="region" aria-label="Skill text">
        {selected && <button type="button" className="library-back" onClick={() => {
          setPane("list");
          focusAfterSwap(document, '[data-panel="skills"] .library-card[aria-pressed="true"]');
        }}>Back to skills</button>}
        {selected ? <h2>{selected}</h2> : <p>Select a skill to read it.</p>}
        {selected && text === null && !readError && <p role="status">Loading skill…</p>}
        {readError && <p className="load-error" role="status">{readError}</p>}
        {text !== null && <pre className="library-text" data-skill-text>{text}</pre>}
      </div>
    </section>
  );
}
