# UI reference

Reference: https://github.com/deepseek-ai/deepseek-harness
Inspected revision: fcc0ad462172522aaf5c93a7b2e01f6b9f0b0159

The FKJOB interface follows the reference geometry and interaction patterns: a 280px session sidebar, centered hero composer, docked composer, collapsible execution details and on-demand details. The implementation uses this project’s React/shadcn components and existing Python service. DeepSeek branding and plugin runtime are not included.

Colors use shadcn's default neutral theme: black and white surfaces and controls, with neutral gray borders, labels and focus states.

The plugin experience references https://chatgpt.com/plugins and its GitHub detail page, inspected on 2026-11-11. The directory uses a title, search, compact icon/name/description rows and a separate connect action. Details show capabilities, sample prompts and connection management. FKJOB has three local registry entries: BOSS via a managed local Chrome session (with the legacy extension bridge retained), and Liepin/51job via JSON import only. This is an independent implementation, without ChatGPT assets or authentication flows. Connection status comes from the existing API heartbeat; clicking connect never marks a plugin connected. Navigation preserves the selected conversation and draft. User settings remain in the avatar menu.

Source references:
- packages/client/ui-layout/src/client/columns.ts
- packages/client/ui-sidebar/src/client/SidebarRoot.module.css
- packages/client/ui-conversation/src/client/skeleton/{ConversationRoot,HeroShell,InputBar}.module.css
- packages/client/ui-theme/src/styles/design-platform.css

Reference project license:

MIT License

Copyright (c) 2026 DeepSeek

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.

BOSS connection now launches the local browser directly from the connect action. Users log in once in that window; the dialog polls the session state, without extension installation or pairing-code steps. Login detection, window closure, explicit disconnect and sending permission are reflected in the UI.
