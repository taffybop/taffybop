import { WorkspaceGate } from "../workspace-gate";
import { DocumentsWorkspace } from "../documents-workspace";

export default function DocumentsPage() { return <WorkspaceGate><DocumentsWorkspace /></WorkspaceGate>; }
