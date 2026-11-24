import { WorkspaceGate } from "../workspace-gate";
import { AccountWorkspace } from "../account-workspace";
export default function UsagePage() { return <WorkspaceGate><AccountWorkspace /></WorkspaceGate>; }
