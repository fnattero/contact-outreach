import { describe, expect, it } from "vitest";
import { formatWaitDeadline, waitHoursLabel, waitHoursOptions } from "@/lib/ai-wait";

describe("how long work may wait for the AI", () => {
  it("says hours and whole days in plain words", () => {
    expect(waitHoursLabel(1)).toBe("1 hora");
    expect(waitHoursLabel(6)).toBe("6 horas");
    expect(waitHoursLabel(24)).toBe("1 día");
    expect(waitHoursLabel(72)).toBe("3 días");
    expect(waitHoursLabel(30)).toBe("30 horas");
  });

  it("offers only choices inside the bounds and always keeps the saved one", () => {
    expect(waitHoursOptions(2, 48, 6).map((option) => option.value)).toEqual([2, 6, 12, 24, 48]);
    expect(waitHoursOptions(1, 72, 30).map((option) => option.value)).toEqual([1, 2, 6, 12, 24, 30, 48, 72]);
  });

  it("shows the deadline in Buenos Aires time", () => {
    expect(formatWaitDeadline("2026-10-01T19:30:00Z")).toMatch(/16:30/);
  });
});
