import { Alert, Badge, Code, Group, Stack, Table, Text, Title } from "@mantine/core";
import type { Diff, RowChange, RowRef } from "../api";

// Shows a diff exactly as the server sent it.  Without the view_data permission the server has
// already removed every value and key (decision 64): rows are then shown by record identity only.

function show(v: string | null | undefined) {
  return v === null || v === undefined ? <Text span c="dimmed">NULL</Text> : <Code>{v}</Code>;
}

function Rows({ title, rows, color }: { title: string; rows: RowRef[]; color: string }) {
  if (!rows.length) return null;
  return (
    <Stack gap={4}>
      <Text fw={600} c={color}>{title} ({rows.length})</Text>
      <Table striped withTableBorder fz="sm">
        <Table.Tbody>
          {rows.map((r) => (
            <Table.Tr key={r.record}>
              <Table.Td>{r.key !== undefined ? <Code>{r.key}</Code> : <Text span c="dimmed">record {r.record.slice(0, 8)}</Text>}</Table.Td>
              <Table.Td>
                {r.values ? Object.entries(r.values).map(([k, v]) => <Text key={k} span mr="sm">{k}={show(v)}</Text>) : null}
              </Table.Td>
            </Table.Tr>
          ))}
        </Table.Tbody>
      </Table>
    </Stack>
  );
}

function Changes({ title, rows }: { title: string; rows: RowChange[] }) {
  if (!rows.length) return null;
  return (
    <Stack gap={4}>
      <Text fw={600} c="blue">{title} ({rows.length})</Text>
      <Table striped withTableBorder fz="sm">
        <Table.Thead>
          <Table.Tr><Table.Th>row</Table.Th><Table.Th>column</Table.Th><Table.Th>before</Table.Th><Table.Th>after</Table.Th></Table.Tr>
        </Table.Thead>
        <Table.Tbody>
          {rows.flatMap((c) => c.columns.map((col, i) => (
            <Table.Tr key={`${c.record}-${col}`}>
              <Table.Td>{i === 0 ? (c.new_key !== undefined ? <Code>{c.new_key}</Code> : <Text span c="dimmed">record {c.record.slice(0, 8)}</Text>) : null}</Table.Td>
              <Table.Td>{col}</Table.Td>
              <Table.Td>{c.values ? show(c.values[col]?.old) : <Text span c="dimmed">hidden</Text>}</Table.Td>
              <Table.Td>{c.values ? show(c.values[col]?.new) : <Text span c="dimmed">hidden</Text>}</Table.Td>
            </Table.Tr>
          )))}
        </Table.Tbody>
      </Table>
    </Stack>
  );
}

export function DiffView({ diff }: { diff: Diff }) {
  const tables = Object.entries(diff.tables);
  const nothing = !diff.schema.length && !tables.length && !Object.keys(diff.tables_added).length
    && !Object.keys(diff.tables_removed).length;
  return (
    <Stack>
      {!diff.view_data && (
        <Alert color="gray" title="Row values hidden">
          You can see which rows and columns changed, but not their values: that needs the view-data permission.
        </Alert>
      )}
      {nothing && <Text c="dimmed">No differences.</Text>}
      {diff.schema.length > 0 && (
        <Stack gap={4}>
          <Title order={4}>Schema</Title>
          <Table withTableBorder fz="sm">
            <Table.Tbody>
              {diff.schema.map((c) => (
                <Table.Tr key={`${c.what}:${c.name}:${c.change}`}>
                  <Table.Td><Badge variant="light">{c.change}</Badge></Table.Td>
                  <Table.Td>{c.what}</Table.Td><Table.Td><Code>{c.name}</Code></Table.Td><Table.Td>{c.detail}</Table.Td>
                </Table.Tr>
              ))}
            </Table.Tbody>
          </Table>
        </Stack>
      )}
      {tables.map(([name, t]) => (
        <Stack key={name} gap="xs">
          <Group gap="xs">
            <Title order={4}>{name}</Title>
            <Badge color="green">+{t.counts.added}</Badge><Badge color="blue">~{t.counts.changed}</Badge>
            <Badge color="red">-{t.counts.removed}</Badge>
          </Group>
          <Changes title="Changed" rows={t.changed} />
          <Changes title="Key changed" rows={t.key_changed} />
          <Rows title="Added" rows={t.added} color="green" />
          <Rows title="Removed" rows={t.removed} color="red" />
        </Stack>
      ))}
    </Stack>
  );
}
