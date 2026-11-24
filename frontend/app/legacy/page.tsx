import { WorkspaceGate } from "../workspace-gate";
import { LlamaParseWorkspace } from "../llamaparse-workspace";

export default function LegacyPage() { return <WorkspaceGate><LlamaParseWorkspace /></WorkspaceGate>; }
