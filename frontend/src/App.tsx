import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { RouterProvider } from "react-router-dom";
import { defaultRetry } from "./lib/api/client";
import { AuthProvider } from "./lib/auth-context";
import { OrgProvider } from "./lib/org-context";
import { router } from "./routes";

// TanStack's default (3 retries with backoff, ~7s) would leave a not-found
// page on "Loading..." for ~7s, so retries go through `defaultRetry`.
// Exported so App.test.tsx exercises the real policy.
export const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      retry: defaultRetry,
    },
  },
});

function App() {
  return (
    <QueryClientProvider client={queryClient}>
      <AuthProvider>
        <OrgProvider>
          <RouterProvider router={router} />
        </OrgProvider>
      </AuthProvider>
    </QueryClientProvider>
  );
}

export default App;
