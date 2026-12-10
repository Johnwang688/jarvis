import { describe, expect, it } from "vitest";
import { shortSpan, span } from "../src/Status";

describe("time spans", () => {
  it.each([
    [0, "0 s", "0s"], [59, "59 s", "59s"], [60, "1 min", "1m"], [3599, "59 min", "59m"],
    [3600, "1 h", "1h"], [5 * 3600, "5 h", "5h"], [5 * 3600 + 60, "5 h 1 min", "5h"],
    [22 * 3600 + 13 * 60, "22 h 13 min", "22h"], [86_400, "1 d", "1d"], [2 * 86_400 + 4 * 3600, "2 d 4 h", "2d"],
    [-30, "0 s", "0s"],
  ])("%i s reads %s, short %s, and never prints a zero unit", (seconds, full, short) => {
    expect(span(seconds)).toBe(full);
    expect(shortSpan(seconds)).toBe(short);
  });
});
