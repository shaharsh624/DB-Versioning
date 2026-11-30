import { Alert, Anchor, Badge, Button, Group, Select, Stack, Table, Text, TextInput, Textarea, Title } from "@mantine/core";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { api, type Refs } from "../api";

export type MRSummary = {
  id: number; title: string; source: string; target: string; author: string; state: string;
  created_at: string; preview_status: string | null;
};

const previewColor: Record<string, string> = { clean: "green", conflicts: "red", running: "blue", failed: "orange" };

export function MergeRequestList({ repo }: { repo: string }) {
  const list = useQuery({ queryKey: ["mrs", repo], queryFn: () => api<MRSummary[]>(`/repos/${repo}/merge-requests?state=all`) });
  return (
    <Stack gap="xs">
      <Group justify="space-between">
        <Title order={3}>Merge requests</Title>
        <Button component={Link} to={`/repos/${repo}/merge-requests/new`} size="xs">New merge request</Button>
      </Group>
      {!list.data?.length && <Text c="dimmed">None yet.</Text>}
      {!!list.data?.length && (
        <Table withTableBorder striped>
          <Table.Tbody>
            {list.data.map((m) => (
              <Table.Tr key={m.id}>
                <Table.Td>#{m.id}</Table.Td>
                <Table.Td><Anchor component={Link} to={`/repos/${repo}/merge-requests/${m.id}`}>{m.title}</Anchor></Table.Td>
                <Table.Td>{m.source} → {m.target}</Table.Td>
                <Table.Td><Badge variant="light">{m.state}</Badge></Table.Td>
                <Table.Td>{m.preview_status && <Badge color={previewColor[m.preview_status]}>{m.preview_status}</Badge>}</Table.Td>
              </Table.Tr>
            ))}
          </Table.Tbody>
        </Table>
      )}
    </Stack>
  );
}

export function NewMergeRequest({ repo }: { repo: string }) {
  const qc = useQueryClient();
  const nav = useNavigate();
  const refs = useQuery({ queryKey: ["refs", repo], queryFn: () => api<Refs>(`/repos/${repo}/refs`) });
  const branches = Object.keys(refs.data?.branches ?? {});
  const [source, setSource] = useState<string | null>(null);
  const [target, setTarget] = useState<string | null>("main");
  const [title, setTitle] = useState("");
  const [description, setDescription] = useState("");
  const create = useMutation({
    mutationFn: () => api<{ id: number }>(`/repos/${repo}/merge-requests`, {
      method: "POST", body: JSON.stringify({ source, target, title, description }) }),
    onSuccess: async (r) => { await qc.invalidateQueries({ queryKey: ["mrs", repo] }); nav(`/repos/${repo}/merge-requests/${r.id}`); },
  });
  return (
    <Stack maw={640}>
      <Anchor component={Link} to={`/repos/${repo}`}>← {repo}</Anchor>
      <Title order={2}>New merge request</Title>
      {create.error && <Alert color="red">{(create.error as Error).message}</Alert>}
      <Group grow>
        <Select label="Merge" data={branches} value={source} onChange={setSource} />
        <Select label="into" data={branches} value={target} onChange={setTarget} />
      </Group>
      <TextInput label="Title" value={title} onChange={(e) => setTitle(e.currentTarget.value)} required />
      <Textarea label="Description" value={description} onChange={(e) => setDescription(e.currentTarget.value)} autosize minRows={3} />
      <Button onClick={() => create.mutate()} loading={create.isPending} disabled={!source || !target || !title}>
        Open merge request
      </Button>
    </Stack>
  );
}
