import { describe, expect, it } from "vitest";
import { readCADSteps } from "./cadSteps";

const step = { key: 1, name: "load", scale: "1", duration: "1.25", increments: "5", outputInterval: "2" };

describe("CAD static step schedule", () => {
  it("preserves the selected Abaqus output schedule and rejects it for CalculiX", () => {
    expect(readCADSteps([step], 10, "abaqus")).toEqual({
      steps: [{ step_id: "load", sequence: 1, load_scale: 1, duration: 1.25, increments: 5, output_interval: 2 }],
    });
    expect(readCADSteps([step], 10, "calculix")).toEqual({ row: 1, issue: "第 {0} 步：CalculiX 只接受一个增量。" });
  });

  it("rejects an interval beyond the solve increment count", () => {
    expect(readCADSteps([{ ...step, outputInterval: "6" }], 10, "abaqus")).toMatchObject({ row: 1, issue: expect.any(String) });
  });
});
