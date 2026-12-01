import { AppShell, Button, Group, Loader, Text, Title } from "@mantine/core";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, Route, Routes, useParams } from "react-router-dom";
import { api, ApiError, signOut, type Me } from "./api";
import { Commit } from "./pages/Commit";
import { Compare } from "./pages/Compare";
import { Login } from "./pages/Login";
import { MergeRequest } from "./pages/MergeRequest";
import { NewMergeRequest } from "./pages/MergeRequests";
import { Repo } from "./pages/Repo";
import { Repos } from "./pages/Repos";

function NewMR() {
  const { repo = "" } = useParams();
  return <NewMergeRequest repo={repo} />;
}

export function App() {
  const qc = useQueryClient();
  const me = useQuery({
    queryKey: ["me"], queryFn: () => api<Me>("/me"),
    retry: (n, e) => !(e instanceof ApiError && e.status === 401) && n < 2,
  });
  if (me.isLoading) return <Loader m="xl" />;
  const signedIn = !!me.data && !me.error;
  return (
    <AppShell header={{ height: 56 }} padding="md">
      <AppShell.Header>
        <Group h="100%" px="md" justify="space-between">
          <Title order={3}><Link to="/" style={{ color: "inherit", textDecoration: "none" }}>pgv</Link></Title>
          {signedIn && (
            <Group>
              <Text size="sm">{me.data!.username}{me.data!.is_admin ? " (admin)" : ""}</Text>
              <Button size="xs" variant="subtle" onClick={async () => {
                await signOut();
                qc.removeQueries({ predicate: (q) => q.queryKey[0] !== "me" });    // no data of this user remains
                await qc.resetQueries({ queryKey: ["me"] });                        // ask again: now signed out
              }}>
                Sign out
              </Button>
            </Group>
          )}
        </Group>
      </AppShell.Header>
      <AppShell.Main>
        {!signedIn ? <Login /> : (
          <Routes>
            <Route path="/" element={<Repos />} />
            <Route path="/repos/:repo" element={<Repo />} />
            <Route path="/repos/:repo/commits/:id" element={<Commit />} />
            <Route path="/repos/:repo/compare" element={<Compare />} />
            <Route path="/repos/:repo/merge-requests/new" element={<NewMR />} />
            <Route path="/repos/:repo/merge-requests/:id" element={<MergeRequest />} />
            <Route path="*" element={<Text>Not found.</Text>} />
          </Routes>
        )}
      </AppShell.Main>
    </AppShell>
  );
}
