# frontend/hooks

React hooks that own server state and timing: TanStack Query queries and mutations over the clients in
`frontend/lib/`, the download watcher, and `useReviewWorkflow`, the state machine behind the record
workbench. Components read and write the backend only through these hooks or the `lib` functions.

| File | What it is |
| --- | --- |
| `use-review-workflow.ts` | `useReviewWorkflow(documentId)`: boot from the stored record, watch a segment or summarize run (1 s status poll), the row buffer with 800 ms autosave, the touched set, stop and restart, `reloadRows()` after other tabs write |
| `use-documents.ts` | `useDocuments(owner?)` (`["documents"]`, or `["documents", "owner", id]` for an admin viewing another reviewer; polls every 2 s while any record has an active job), `useTeamQueue()` (`["documents", "queue"]`, polled every 30 s), `useCombineReceivedFiles()` ("Upload records", the web app's one upload), `useUploadEdit(id)` (`["upload", id]`: what the record was uploaded with, read once per opening of Edit upload and dropped when it closes) and `useSaveUploadEdit()` (the lists, the record and its billing sheet read again), `useAssignDocument()` (an admin moving a record to another reviewer), `useDeleteDocument()`, `useStartIdentification()` |
| `use-duplicates.ts` | `duplicatesKey()`, `useDuplicates()` (polls every 2 s while the dedup job is queued or running), `useResolveDuplicate()`, `useStartDedup()` |
| `use-summaries.ts` | `summariesKey()`, `useSummaries()`, `useSaveSummary()`, `useResummarize()`, `redraftKey()`, `usePendingRedrafts()`, `MAX_PARALLEL_REDRAFTS`; saves patch the cached list in place, a re-draft or a category change re-reads it, and running re-drafts are read from the mutation cache so they outlive the view |
| `use-admin.ts` | `useAccounts(enabled)` (the accounts an admin can pick on the records page), `useCategories()`, `useCreateCategory()`, `useUpdateCategory()`, `useSavePrompt()`, `useRevertPrompt()`, `useReprocess()` |
| `use-auth.ts` | `useLogin()` (refreshes `["current-user"]`), `useRegister()`, `useForgotPassword()`, `useResetPassword()` |
| `use-current-user.ts` | `useCurrentUser()`: `GET /api/users/me`, no retry, 5 minute stale time |
| `use-download-watch.ts` | `useDownloadWatch(prepared)`: asks the server every 2 s how a handed-over download is going and returns one sentence, a tone and whether it is still watching |
| `use-review-workflow.test.tsx` | Boot decisions, polling outcomes, autosave, flush on leave, stop and restart, summaries invalidation |
| `use-review-workflow.touched-keys.test.tsx` | Switching documents drops the previous document's touched fields; an unsaved edit on the current document stays protected |
| `use-documents.test.tsx`, `use-duplicates.test.tsx`, `use-summaries.test.tsx`, `use-admin.test.tsx`, `use-auth.test.tsx`, `use-current-user.test.tsx` | Polling conditions, the endpoint each mutation calls, invalidation and cache patches |
| `use-download-watch.test.tsx` | Each download state, the 30 s "not started" sentence, recovery after an interruption, a failed status request, the 15 minute limit, letting go |

Query defaults (30 s stale time, no refetch on focus, one retry except 401, 403 and 404, the 401
redirect) come from `frontend/app/providers.tsx`.

## Use, run and test

```bash
cd frontend
pnpm exec vitest run hooks
```

Hook tests render with `renderHook` inside a `QueryClientProvider` built per test, and mock the `lib`
module the hook calls.

## Documentation

- [The record workbench](../../docs/explanation/frontend-workbench.md)
- [Frontend routes and data reference](../../docs/reference/frontend-routes-and-data.md) (query keys and polling)
- [How to extend the frontend](../../docs/how-to/extend-the-frontend.md)
