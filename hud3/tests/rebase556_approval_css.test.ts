import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { expect, it } from "vitest";

it("gives the work-start Brief the full row width in the centre split", () => {
  const css = readFileSync(resolve(__dirname, "../src/components/approvals/approvals.css"), "utf8");
  const sheet = document.head.appendChild(document.createElement("style"));
  sheet.textContent = css;
  const box = document.body.appendChild(document.createElement("div"));
  document.documentElement.setAttribute("data-hud3-window", "");
  box.innerHTML = `<div class="agent-grid" data-tab="work">
    <div class="agent-view"></div>
    <div class="agent-center" data-split>
      <section class="work-detail" data-detail></section>
      <section class="agent-panel agent-chat" data-panel="chat">
        <section class="approval-card">
          <dl class="approval-summary">
            <div class="approval-field approval-brief"><dt>Brief</dt><dd>
              ${"Review the example report and describe the test results. ".repeat(25)}
            </dd></div>
          </dl>
        </section>
      </section>
    </div>
    <div class="agent-side"><section class="agent-feed" data-panel="briefs"></section></div>
  </div>`;
  try {
    const brief = box.querySelector(".approval-brief")!;
    expect(getComputedStyle(brief).gridTemplateColumns).toBe("minmax(0, 1fr)");
  } finally {
    document.documentElement.removeAttribute("data-hud3-window");
    box.remove();
    sheet.remove();
  }
});
