import { Anchor, Group, Loader, Select, Stack, Text, Title } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { Link, useParams } from "react-router-dom";
import { api, short, type Compare as CompareT, type Refs } from "../api";
import { DiffView } from "../components/DiffView";

export function Compare() {
  const { repo = "" } = useParams();
  const refs = useQuery({ queryKey: ["refs", repo], queryFn: () => api<Refs>(`/repos/${repo}/refs`) });
  const branches = Object.keys(refs.data?.branches ?? {});
  const [base, setBase] = useState<string | null>(null);
  const [head, setHead] = useState<string | null>(null);
  const cmp = useQuery({
    queryKey: ["compare", repo, base, head], enabled: !!base && !!head,
    queryFn: () => api<CompareT>(`/repos/${repo}/compare?base=${encodeURIComponent(base!)}&head=${encodeURIComponent(head!)}`),
  });
  return (
    <Stack>
      <Anchor component={Link} to={`/repos/${repo}`}>← {repo}</Anchor>
      <Title order={2}>Compare branches</Title>
      <Group>
        <Select label="Base" data={branches} value={base} onChange={setBase} w={220} />
        <Select label="Head" data={branches} value={head} onChange={setHead} w={220} />
      </Group>
      {cmp.isLoading && <Loader />}
      {cmp.error && <Text c="red">{(cmp.error as Error).message}</Text>}
      {cmp.data && (
        <Stack>
          <Text>
            {head} is {cmp.data.ahead} commit(s) ahead and {cmp.data.behind} behind {base}; common ancestor {short(cmp.data.merge_base)}.
          </Text>
          {cmp.data.diff_error && <Text c="orange">{cmp.data.diff_error}</Text>}
          {cmp.data.diff && <DiffView diff={cmp.data.diff} />}
        </Stack>
      )}
    </Stack>
  );
}
