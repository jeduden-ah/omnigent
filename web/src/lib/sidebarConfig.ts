import { createContext } from "react";
import { appConfig } from "@/appConfig";
import { pinProjectKey, type PinProjectRow, type PinScope } from "@/lib/sessionListCache";

export type { SidebarConfig } from "@/appConfig";

export const sidebarConfig = appConfig.sidebar;
export const SidebarConfigContext = createContext(sidebarConfig);
/**
 * Whether pinning `row` in `scope` would go over that scope's pin limit: the
 * global Pinned section and each project have separate limits.
 */
export type PinCapacityCheck = (row: PinProjectRow, scope: PinScope) => boolean;
export const PinCapacityContext = createContext<PinCapacityCheck>(() => false);

/** The scope a plain "Pin" uses: the viewer's own project the session is in, else global. */
export function defaultPinScope(row: PinProjectRow): PinScope {
  return pinProjectKey(row) ? "project" : "global";
}
