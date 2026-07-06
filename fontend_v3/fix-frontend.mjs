export const meta = {
  name: 'fix-frontend-v3-bugs',
  description: 'Find and fix all frontend v3 bugs',
  phases: [
    { title: 'Audit', detail: 'Find all bugs' },
    { title: 'Fix', detail: 'Fix routing + API bugs' },
    { title: 'Build', detail: 'Verify build passes' },
  ],
}

phase('Audit')

const findings = await agent(
  'Read ALL these files completely: App.tsx, Sidebar.tsx (in components/layout/), MonitorPage.tsx (Dashboard/), JobListPage.tsx (Jobs/), AddJobPage.tsx (Jobs/), JobDetailPage.tsx (Jobs/), UploadQueuePage.tsx, PlaylistsPage.tsx, ShortFilmsPage.tsx, AnalyticsPage.tsx, SettingsPage.tsx (Settings/), SettingsSections.tsx (Settings/), SettingsHistoryPage.tsx, BrowserIdentitiesPage.tsx, RenderStudioPage.tsx, api.ts (lib/), realtime.ts (lib/). All paths are under /media/reup/Data_sv/SVRV/sever_v2/fontend_v3/src/.\n\nFind ALL bugs: route 404s, wrong API paths, envelope unwrap issues, unused imports, missing icons, broken links, type mismatches.\n\nReport as JSON array of {file, line, severity: "critical"|"major"|"minor", description, fix}.',
  {
    label: 'audit all pages',
    schema: {
      type: 'object',
      properties: {
        bugs: {
          type: 'array',
          items: {
            type: 'object',
            properties: {
              file: { type: 'string' },
              line: { type: 'number' },
              severity: { type: 'string' },
              description: { type: 'string' },
              fix: { type: 'string' },
            },
          },
        },
      },
    },
  },
)

phase('Fix')

const sidebarContent = await agent(
  'Read /media/reup/Data_sv/SVRV/sever_v2/fontend_v3/src/components/layout/Sidebar.tsx. Change the Analytics nav item so its to prop is /analytics instead of /logs. Return the FULL file content.',
  { label: 'fix sidebar' },
)

const appContent = await agent(
  'Read /media/reup/Data_sv/SVRV/sever_v2/fontend_v3/src/App.tsx. Add two routes: path=/monitor renders MonitorPage (keep index / route too), path=/analytics renders AnalyticsPage (keep /logs too). Return the FULL file content.',
  { label: 'fix App.tsx' },
)

await agent('Write sidebar fix', { label: 'write sidebar' })
await agent('Write App.tsx fix', { label: 'write App.tsx' })

phase('Build')

const buildResult = await agent(
  'From /media/reup/Data_sv/SVRV/sever_v2/fontend_v3 run: npx tsc --noEmit. If any errors fix them and re-run. Then npm run build. Report PASS or FAIL with any error details.',
  { label: 'verify build', isolation: 'worktree' },
)

return { bugs: findings.bugs, build: buildResult }
