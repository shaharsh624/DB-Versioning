import { Alert, Anchor, Badge, Button, Group, List, Loader, Paper, Stack, Table, Text, Textarea, Title } from "@mantine/core";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { Link, useParams } from "react-router-dom";
import { api, short } from "../api";

type ConflictShape = { kind: string; table: string | null; record: string | null; columns: string[]; detail?: string };
export type MRDetail = {
  id: number; title: string; description: string; source: string; target: string; author: string; state: string;
  merged_commit: string | null; preview_status: string | null; preview_conflicts: ConflictShape[] | null;
  preview_error: string | null; merge_status: string | null; merge_error: string | null;
  source_head: string | null; target_head: string | null; fresh: boolean; required_approvals: number;
  approvals: { username: string; at: string; current: boolean }[]; comments: { username: string; at: string; body: string }[];
  can_merge: boolean; blockers: string[];
};

export function MergeRequest() {
  const { repo = "", id = "" } = useParams();
  const qc = useQueryClient();
  const key = ["mr", repo, id];
  const mr = useQuery({
    queryKey: key, queryFn: () => api<MRDetail>(`/repos/${repo}/merge-requests/${id}`),
    refetchInterval: (q) => (q.state.data?.preview_status === "running" || q.state.data?.merge_status === "running" ? 1000 : false),
  });
  const conflicts = useQuery({
    queryKey: ["mr-conflicts", repo, id], enabled: mr.data?.preview_status === "conflicts",
    queryFn: () => api<{ view_data: boolean; conflicts: ConflictShape[] }>(`/repos/${repo}/merge-requests/${id}/conflicts`),
  });
  const act = useMutation({
    mutationFn: (path: string) => api(`/repos/${repo}/merge-requests/${id}/${path}`, { method: "POST" }),
    onSettled: () => qc.invalidateQueries({ queryKey: key }),
  });
  const [comment, setComment] = useState("");
  const addComment = useMutation({
    mutationFn: () => api(`/repos/${repo}/merge-requests/${id}/comments`, { method: "POST", body: JSON.stringify({ body: comment }) }),
    onSuccess: () => { setComment(""); qc.invalidateQueries({ queryKey: key }); },
  });
  if (mr.isLoading) return <Loader />;
  if (mr.error) return <Text c="red">{(mr.error as Error).message}</Text>;
  const m = mr.data!;
  const running = m.preview_status === "running" || m.merge_status === "running";
  return (
    <Stack>
      <Anchor component={Link} to={`/repos/${repo}`}>← {repo}</Anchor>
      <Group>
        <Title order={2}>#{m.id} {m.title}</Title>
        <Badge size="lg" color={m.state === "merged" ? "violet" : m.state === "closed" ? "gray" : "green"}>{m.state}</Badge>
      </Group>
      <Text>{m.author} wants to merge <b>{m.source}</b> ({short(m.source_head)}) into <b>{m.target}</b> ({short(m.target_head)})</Text>
      {m.description && <Paper withBorder p="sm"><Text style={{ whiteSpace: "pre-wrap" }}>{m.description}</Text></Paper>}
      {m.state === "merged" && m.merged_commit && (
        <Alert color="violet" title="Merged">
          Merge commit <Anchor component={Link} to={`/repos/${repo}/commits/${m.merged_commit}`} ff="monospace">{short(m.merged_commit)}</Anchor>
        </Alert>
      )}
      {act.error && <Alert color="red">{(act.error as Error).message}</Alert>}
      {m.merge_status === "failed" && <Alert color="orange" title="The merge did not happen">{m.merge_error}</Alert>}
      <Paper withBorder p="sm">
        <Group justify="space-between">
          <Group>
            <Text fw={600}>Preview</Text>
            {running ? <Loader size="xs" /> : <Badge color={m.preview_status === "clean" ? "green" : m.preview_status === "conflicts" ? "red" : "gray"}>
              {m.preview_status ?? "not run"}{m.preview_status && !m.fresh ? " (out of date)" : ""}</Badge>}
          </Group>
          {m.state === "open" && (
            <Group>
              <Button size="xs" variant="light" onClick={() => act.mutate("preview")} disabled={running}>Run preview</Button>
              <Button size="xs" variant="light" onClick={() => act.mutate("approve")}>Approve</Button>
              <Button size="xs" color="violet" onClick={() => act.mutate("merge")} disabled={!m.can_merge || running}>Merge</Button>
              <Button size="xs" variant="subtle" color="gray" onClick={() => act.mutate("close")}>Close</Button>
            </Group>
          )}
        </Group>
        {m.preview_error && <Text c="orange" size="sm">{m.preview_error}</Text>}
        {m.state === "open" && m.blockers.length > 0 && (
          <List size="sm" mt="xs">{m.blockers.map((b) => <List.Item key={b}>{b}</List.Item>)}</List>
        )}
        <Text size="sm" mt="xs" c="dimmed">
          Approvals: {m.approvals.filter((a) => a.current).length} on the current head (required: {m.required_approvals})
          {m.approvals.length > 0 && ` · ${m.approvals.map((a) => a.username + (a.current ? "" : " (older head)")).join(", ")}`}
        </Text>
      </Paper>
      {m.preview_status === "conflicts" && (
        <Stack gap="xs">
          <Title order={4}>Conflicts</Title>
          {conflicts.data && !conflicts.data.view_data && (
            <Text size="sm" c="dimmed">Details hidden: they can contain row values (needs the view-data permission).</Text>
          )}
          <Table withTableBorder fz="sm">
            <Table.Thead><Table.Tr><Table.Th>kind</Table.Th><Table.Th>table</Table.Th><Table.Th>columns</Table.Th><Table.Th>detail</Table.Th></Table.Tr></Table.Thead>
            <Table.Tbody>
              {(conflicts.data?.conflicts ?? m.preview_conflicts ?? []).map((c, i) => (
                <Table.Tr key={i}>
                  <Table.Td><Badge color="red" variant="light">{c.kind}</Badge></Table.Td>
                  <Table.Td>{c.table}</Table.Td><Table.Td>{c.columns.join(", ")}</Table.Td>
                  <Table.Td>{c.detail ?? <Text span c="dimmed">record {c.record?.slice(0, 8)}</Text>}</Table.Td>
                </Table.Tr>
              ))}
            </Table.Tbody>
          </Table>
        </Stack>
      )}
      <Title order={4}>Comments</Title>
      {m.comments.map((c, i) => (
        <Paper key={i} withBorder p="xs"><Text size="sm" fw={600}>{c.username}</Text><Text size="sm" style={{ whiteSpace: "pre-wrap" }}>{c.body}</Text></Paper>
      ))}
      <Textarea placeholder="Add a comment" value={comment} onChange={(e) => setComment(e.currentTarget.value)} autosize minRows={2} />
      <Group><Button size="xs" onClick={() => addComment.mutate()} disabled={!comment.trim()} loading={addComment.isPending}>Comment</Button></Group>
    </Stack>
  );
}
