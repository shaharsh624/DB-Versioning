import { Anchor, Badge, Button, Group, Loader, Select, Stack, Table, Text, Title } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { Link, useParams } from "react-router-dom";
import { api, short, type CommitInfo, type Refs } from "../api";
import { MergeRequestList } from "./MergeRequests";

export function Repo() {
  const { repo = "" } = useParams();
  const refs = useQuery({ queryKey: ["refs", repo], queryFn: () => api<Refs>(`/repos/${repo}/refs`) });
  const branches = Object.keys(refs.data?.branches ?? {});
  const [branch, setBranch] = useState<string | null>(null);
  const current = branch ?? (branches.includes("main") ? "main" : branches[0]) ?? null;
  const log = useQuery({
    queryKey: ["log", repo, current], enabled: !!current,
    queryFn: () => api<CommitInfo[]>(`/repos/${repo}/log?ref=${encodeURIComponent(current!)}&limit=100`),
  });
  if (refs.isLoading) return <Loader />;
  if (refs.error) return <Text c="red">{(refs.error as Error).message}</Text>;
  return (
    <Stack>
      <Group justify="space-between">
        <Title order={2}>{repo}</Title>
        <Button component={Link} to={`/repos/${repo}/compare`} variant="light">Compare branches</Button>
      </Group>
      {!branches.length ? <Text c="dimmed">No branches yet: push one with `pgv push`.</Text> : (
        <Group>
          <Select label="Branch" data={branches} value={current} onChange={setBranch} allowDeselect={false} w={240} />
          {current && refs.data?.protected[current] !== undefined && <Badge mt="lg" color="orange">protected</Badge>}
        </Group>
      )}
      <MergeRequestList repo={repo} />
      <Title order={3}>History</Title>
      {log.isLoading && <Loader />}
      <Table striped withTableBorder>
        <Table.Thead><Table.Tr><Table.Th>commit</Table.Th><Table.Th>message</Table.Th><Table.Th>author</Table.Th><Table.Th>time (UTC)</Table.Th></Table.Tr></Table.Thead>
        <Table.Tbody>
          {log.data?.map((c) => (
            <Table.Tr key={c.id}>
              <Table.Td><Anchor component={Link} to={`/repos/${repo}/commits/${c.id}`} ff="monospace">{short(c.id)}</Anchor></Table.Td>
              <Table.Td>{c.message.split("\n")[0]}</Table.Td>
              <Table.Td>{c.author}</Table.Td>
              <Table.Td>{c.time.replace("T", " ").slice(0, 19)}</Table.Td>
            </Table.Tr>
          ))}
        </Table.Tbody>
      </Table>
    </Stack>
  );
}
