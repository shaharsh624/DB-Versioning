import { MantineProvider } from "@mantine/core";
import { render, screen } from "@testing-library/react";
import type { Diff } from "../api";
import { DiffView } from "./DiffView";

const base: Omit<Diff, "view_data" | "tables"> = {
  old: "a".repeat(64), new: "b".repeat(64), schema: [], tables_added: {}, tables_removed: {},
};

function renderDiff(diff: Diff) {
  return render(<MantineProvider><DiffView diff={diff} /></MantineProvider>);
}

test("with view_data: keys and before/after values are shown", () => {
  renderDiff({
    ...base, view_data: true,
    tables: { "public.person": {
      added: [], removed: [], key_changed: [],
      changed: [{ record: "11111111-2222", columns: ["note"], old_key: "eve@x", new_key: "eve@x",
                  values: { note: { old: "was-x", new: "now-y" } } }],
      counts: { added: 0, removed: 0, changed: 1, key_changed: 0 } } },
  });
  expect(screen.getByText("eve@x")).toBeTruthy();
  expect(screen.getByText("was-x")).toBeTruthy();
  expect(screen.getByText("now-y")).toBeTruthy();
  expect(screen.queryByText("Row values hidden")).toBeNull();
});

test("without view_data: rows by identity, values marked hidden", () => {
  renderDiff({
    ...base, view_data: false,
    tables: { "public.person": {
      added: [{ record: "33333333-4444" }], removed: [], key_changed: [],
      changed: [{ record: "11111111-2222", columns: ["note"] }],
      counts: { added: 1, removed: 0, changed: 1, key_changed: 0 } } },
  });
  expect(screen.getByText("Row values hidden")).toBeTruthy();
  expect(screen.getAllByText("hidden").length).toBe(2);
  expect(screen.getByText("record 11111111")).toBeTruthy();
  expect(screen.getByText("record 33333333")).toBeTruthy();
});

test("an empty diff says so", () => {
  renderDiff({ ...base, view_data: true, tables: {} });
  expect(screen.getByText("No differences.")).toBeTruthy();
});
