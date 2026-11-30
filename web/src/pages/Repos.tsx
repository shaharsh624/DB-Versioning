import { Anchor, Badge, Loader, Stack, Table, Text, Title } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { api, type Grant } from "../api";

export function Repos() {
  const q = useQuery({ queryKey: ["repos"], queryFn: () => api<Grant[]>("/repos") });
  if (q.isLoading) return <Loader />;
  if (q.error) return <Text c="red">{(q.error as Error).message}</Text>;
  return (
    <Stack>
      <Title order={2}>Repositories</Title>
      {!q.data?.length && <Text c="dimmed">You have no repositories yet. A server administrator can grant you access.</Text>}
      <Table withTableBorder>
        <Table.Tbody>
          {q.data?.map((g) => (
            <Table.Tr key={g.name}>
              <Table.Td><Anchor component={Link} to={`/repos/${encodeURIComponent(g.name)}`}>{g.name}</Anchor></Table.Td>
              <Table.Td><Badge variant="light">{g.role}</Badge></Table.Td>
              <Table.Td>{g.view_data ? <Badge color="teal" variant="light">can see data</Badge> : <Badge color="gray" variant="light">no row data</Badge>}</Table.Td>
            </Table.Tr>
          ))}
        </Table.Tbody>
      </Table>
    </Stack>
  );
}
