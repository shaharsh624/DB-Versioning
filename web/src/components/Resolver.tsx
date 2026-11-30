import { Alert, Badge, Button, Group, Paper, SegmentedControl, Stack, Table, Text, TextInput, Title } from "@mantine/core";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { api } from "../api";

// Resolving merge-request conflicts one by one (decision 66).  Typed values are PostgreSQL text; the
// server checks them in a scratch database during the preview, so nothing typed here is published unchecked.

export type Conflict = { kind: string; table: string | null; record: string | null; columns: string[]; choices: string[]; detail?: string };
type Stored = { table: string; record: string; choice: string; by: string; at: string; values?: Record<string, string | null> | null };
type Info = { role: string; view_data: boolean };

function OneConflict({ base, c, viewData, canWrite, onSaved }: {
  base: string; c: Conflict; viewData: boolean; canWrite: boolean; onSaved: () => void;
}) {
  const choices = c.choices.filter((x) => x !== "edit" || viewData);
  const [choice, setChoice] = useState<string>(choices[0] ?? "");
  const [values, setValues] = useState<Record<string, string>>({});
  const [nulls, setNulls] = useState<Record<string, boolean>>({});
  const save = useMutation({
    mutationFn: () => api(`${base}/resolutions`, {
      method: "PUT",
      body: JSON.stringify({
        table: c.table, record: c.record, choice,
        values: choice === "edit" ? Object.fromEntries(c.columns.map((k) => [k, nulls[k] ? null : values[k] ?? ""])) : null,
      }),
    }),
    onSuccess: onSaved,
  });
  return (
    <Table.Tr>
      <Table.Td><Badge color="red" variant="light">{c.kind}</Badge></Table.Td>
      <Table.Td>{c.table}</Table.Td>
      <Table.Td>{c.columns.join(", ")}</Table.Td>
      <Table.Td>{c.detail ?? <Text span c="dimmed">record {c.record?.slice(0, 8)}</Text>}</Table.Td>
      <Table.Td>
        {canWrite && c.record && choices.length > 0 ? (
          <Stack gap={4}>
            <SegmentedControl size="xs" data={choices} value={choice} onChange={setChoice} aria-label={`resolve ${c.record}`} />
            {choice === "edit" && c.columns.map((col) => (
              <Group key={col} gap={4}>
                <TextInput size="xs" label={col} value={values[col] ?? ""} disabled={!!nulls[col]}
                  onChange={(e) => { const v = e.currentTarget.value; setValues((s) => ({ ...s, [col]: v })); }} />
                <Button size="compact-xs" variant={nulls[col] ? "filled" : "subtle"} mt="lg"
                  onClick={() => setNulls((s) => ({ ...s, [col]: !s[col] }))}>NULL</Button>
              </Group>
            ))}
            <Button size="compact-xs" onClick={() => save.mutate()} loading={save.isPending}>Save resolution</Button>
            {save.error && <Text c="red" size="xs">{(save.error as Error).message}</Text>}
          </Stack>
        ) : <Text size="xs" c="dimmed">{c.record ? "needs write access" : "fix on a branch"}</Text>}
      </Table.Td>
    </Table.Tr>
  );
}

export function Resolver({ repo, id, onChanged }: { repo: string; id: string; onChanged: () => void }) {
  const qc = useQueryClient();
  const base = `/repos/${repo}/merge-requests/${id}`;
  const info = useQuery({ queryKey: ["info", repo], queryFn: () => api<Info>(`/repos/${repo}/info`) });
  const conflicts = useQuery({
    queryKey: ["mr-conflicts", repo, id],
    queryFn: () => api<{ view_data: boolean; conflicts: Conflict[]; resolution_error: string | null }>(`${base}/conflicts`),
  });
  const stored = useQuery({ queryKey: ["mr-resolutions", repo, id], queryFn: () => api<Stored[]>(`${base}/resolutions`) });
  const refresh = () => {
    qc.invalidateQueries({ queryKey: ["mr-conflicts", repo, id] });
    qc.invalidateQueries({ queryKey: ["mr-resolutions", repo, id] });
    onChanged();
  };
  const remove = useMutation({
    mutationFn: (s: Stored) => api(`${base}/resolutions`, { method: "DELETE", body: JSON.stringify({ table: s.table, record: s.record }) }),
    onSuccess: refresh,
  });
  const viewData = !!info.data?.view_data;
  const canWrite = info.data?.role === "write" || info.data?.role === "admin";
  return (
    <Stack gap="xs">
      <Title order={4}>Conflicts</Title>
      {!viewData && <Text size="sm" c="dimmed">Details and values hidden: they can contain row data (needs the view-data permission).</Text>}
      {conflicts.data?.resolution_error && <Alert color="orange">{conflicts.data.resolution_error}</Alert>}
      {conflicts.data && conflicts.data.conflicts.length === 0 && (
        <Text size="sm" c="green">Every conflict has a resolution: run the preview again.</Text>
      )}
      {!!conflicts.data?.conflicts.length && (
        <Table withTableBorder fz="sm">
          <Table.Thead><Table.Tr><Table.Th>kind</Table.Th><Table.Th>table</Table.Th><Table.Th>columns</Table.Th><Table.Th>detail</Table.Th><Table.Th>resolve</Table.Th></Table.Tr></Table.Thead>
          <Table.Tbody>
            {conflicts.data.conflicts.map((c, i) => (
              <OneConflict key={`${c.table}:${c.record}:${i}`} base={base} c={c} viewData={viewData} canWrite={canWrite} onSaved={refresh} />
            ))}
          </Table.Tbody>
        </Table>
      )}
      {!!stored.data?.length && (
        <Paper withBorder p="xs">
          <Text fw={600} size="sm">Resolutions</Text>
          {stored.data.map((s) => (
            <Group key={`${s.table}:${s.record}`} gap="xs">
              <Text size="sm">{s.table} record {s.record.slice(0, 8)}: <b>{s.choice}</b>
                {s.values ? ` (${Object.entries(s.values).map(([k, v]) => `${k}=${v ?? "NULL"}`).join(", ")})` : ""} by {s.by}</Text>
              {canWrite && <Button size="compact-xs" variant="subtle" color="red" onClick={() => remove.mutate(s)}>remove</Button>}
            </Group>
          ))}
        </Paper>
      )}
    </Stack>
  );
}
