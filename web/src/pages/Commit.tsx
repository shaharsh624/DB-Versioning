import { Anchor, Code, Group, Loader, Stack, Table, Text, Title } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import { Link, useParams } from "react-router-dom";
import { api, short, type CommitDetail, type Diff } from "../api";
import { DiffView } from "../components/DiffView";

export function Commit() {
  const { repo = "", id = "" } = useParams();
  const c = useQuery({ queryKey: ["commit", repo, id], queryFn: () => api<CommitDetail>(`/repos/${repo}/commits/${id}`) });
  const parent = c.data?.parents[0];
  const d = useQuery({
    queryKey: ["diff", repo, parent, id], enabled: !!parent,
    queryFn: () => api<Diff>(`/repos/${repo}/diff?old=${parent}&new=${id}`),
  });
  if (c.isLoading) return <Loader />;
  if (c.error) return <Text c="red">{(c.error as Error).message}</Text>;
  const commit = c.data!;
  return (
    <Stack>
      <Anchor component={Link} to={`/repos/${repo}`}>← {repo}</Anchor>
      <Title order={2}>{commit.message.split("\n")[0]}</Title>
      <Group gap="lg">
        <Text>commit <Code>{commit.id}</Code></Text>
        <Text>by {commit.author}</Text>
        <Text>{commit.time.replace("T", " ").slice(0, 19)} UTC</Text>
      </Group>
      {commit.parents.length > 0 && (
        <Text>parents: {commit.parents.map((p) => (
          <Anchor key={p} component={Link} to={`/repos/${repo}/commits/${p}`} ff="monospace" mr="sm">{short(p)}</Anchor>))}
        </Text>
      )}
      <Table withTableBorder fz="sm">
        <Table.Thead><Table.Tr><Table.Th>table</Table.Th><Table.Th>rows</Table.Th><Table.Th>key</Table.Th></Table.Tr></Table.Thead>
        <Table.Tbody>
          {Object.entries(commit.tables).map(([name, t]) => (
            <Table.Tr key={name}><Table.Td>{name}</Table.Td><Table.Td>{t.rows}</Table.Td><Table.Td>{t.key.join(", ")}</Table.Td></Table.Tr>
          ))}
        </Table.Tbody>
      </Table>
      <Title order={3}>Changes {parent ? `since ${short(parent)}` : ""}</Title>
      {!parent && <Text c="dimmed">The first commit: everything is new.</Text>}
      {d.isLoading && <Loader />}
      {d.error && <Text c="red">{(d.error as Error).message}</Text>}
      {d.data && <DiffView diff={d.data} />}
    </Stack>
  );
}
