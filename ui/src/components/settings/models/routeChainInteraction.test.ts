import { describe, expect, it } from "vitest";

import {
  advanceRouteChainInteraction,
  createRouteChainInteraction,
} from "./routeChainInteraction";
import type { RouteHop } from "./types";

const hops: RouteHop[] = [
  { source_id: "src_a", model_id: "model_a" },
  { source_id: "src_b", model_id: "model_b" },
  { source_id: "src_c", model_id: "model_c" },
];

describe("route chain interaction owner", () => {
  it("moves focus and the grabbed identity together without replacing its snapshot", () => {
    const grabbed = advanceRouteChainInteraction(
      createRouteChainInteraction(hops),
      { type: "begin-grab", index: 1 },
    );
    const moved = advanceRouteChainInteraction(grabbed, {
      type: "move-grab",
      direction: -1,
    });

    expect(moved.focusIndex).toBe(0);
    expect(moved.grab?.index).toBe(0);
    expect(moved.draft.map((hop) => hop.source_id)).toEqual([
      "src_b",
      "src_a",
      "src_c",
    ]);
    expect(
      advanceRouteChainInteraction(moved, { type: "cancel-grab" }).draft,
    ).toEqual(hops);
  });

  it("owns the focus result for removals and appends", () => {
    const removed = advanceRouteChainInteraction(
      createRouteChainInteraction(hops),
      { type: "remove", index: 1 },
    );
    expect(removed.focusIndex).toBe(1);

    const appended = advanceRouteChainInteraction(removed, {
      type: "append",
      hop: hops[1],
    });
    expect(appended.focusIndex).toBe(2);
    expect(appended.draft).toEqual([hops[0], hops[2], hops[1]]);
  });

  it("replaces one hop without changing its position", () => {
    const replacement = { source_id: "src_d", model_id: "model_d" };
    const replaced = advanceRouteChainInteraction(
      createRouteChainInteraction(hops),
      { type: "replace", index: 1, hop: replacement },
    );

    expect(replaced.focusIndex).toBe(1);
    expect(replaced.grab).toBeNull();
    expect(replaced.draft).toEqual([hops[0], replacement, hops[2]]);
  });

  it("gives duplicate source+model hops distinct stable rowIds that travel with their row", () => {
    const duplicateHops: RouteHop[] = [
      { source_id: "src_a", model_id: "model_a" },
      { source_id: "src_a", model_id: "model_a" },
      { source_id: "src_b", model_id: "model_b" },
    ];
    const initial = createRouteChainInteraction(duplicateHops);
    expect(new Set(initial.rowIds).size).toBe(3);

    const grabbed = advanceRouteChainInteraction(initial, { type: "begin-grab", index: 0 });
    const moved = advanceRouteChainInteraction(grabbed, { type: "move-grab-to", index: 2 });
    expect(moved.rowIds).toEqual([initial.rowIds[1], initial.rowIds[2], initial.rowIds[0]]);

    const cancelled = advanceRouteChainInteraction(moved, { type: "cancel-grab" });
    expect(cancelled.rowIds).toEqual(initial.rowIds);
    expect(cancelled.draft).toEqual(duplicateHops);
  });
});
