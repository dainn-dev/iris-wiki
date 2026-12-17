import { useEffect, useState, useSyncExternalStore } from "react"
import { getGlobalConfig, type CustomModel } from "@/api/config"

let revision = 0
const listeners = new Set<() => void>()
const subscribe = (listener: () => void) => {
  listeners.add(listener)
  return () => { listeners.delete(listener) }
}
const getRevision = () => revision

export function invalidateModelCatalog(): void {
  revision++
  listeners.forEach((listener) => listener())
}

export function useCustomModels(draftModels?: CustomModel[]): CustomModel[] {
  const version = useSyncExternalStore(subscribe, getRevision)
  const [manual, setManual] = useState<CustomModel[]>([])
  const useDraft = draftModels !== undefined

  // A slow or broken gateway must not hide manual entries.
  useEffect(() => {
    if (useDraft) return
    let cancelled = false
    void getGlobalConfig({ silentForbidden: true }).then((config) => {
      if (!cancelled) setManual(config.custom_models ?? [])
    }).catch(() => { if (!cancelled) setManual([]) })
    return () => { cancelled = true }
  }, [version, useDraft])

  return draftModels ?? manual
}
