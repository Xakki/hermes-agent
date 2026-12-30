import type { AnyGatewayEvent } from '@hermes/shared/gateway-types'

import { t } from '../i18n/runtime.js'

import { promptDeadlineMs } from './createServerRequestHandler.js'
import { getOverlayState, patchOverlayState, SENSITIVE_PROMPTS } from './overlayStore.js'
import { forgetServerRequest } from './serverRequestStore.js'
import { promptTimeoutNotice } from './userMessages.js'

type RequestCancel = Extract<AnyGatewayEvent, { type: 'request.cancel' }>
type RequestDeadline = Extract<AnyGatewayEvent, { type: 'request.deadline' }>

export function updateRequestDeadline({ payload }: RequestDeadline): void {
  const deadlineMs = promptDeadlineMs(payload?.deadline_ms)

  if (payload?.method !== 'approval' || deadlineMs === undefined) {
    return
  }

  patchOverlayState(prev => {
    const approval = prev.approval

    return approval?.requestId === payload.id ? { ...prev, approval: { ...approval, deadlineMs } } : prev
  })
}

function clarifyTimeoutReport({ clarify_decisions, id, method, reason }: NonNullable<RequestCancel['payload']>): null | string {
  const clarify = getOverlayState().clarify

  if (clarify?.requestId !== id || method !== 'clarify' || reason !== 'timeout' || !clarify_decisions) {
    return null
  }

  const lines = clarify.questions.flatMap(q => {
    const choice = clarify_decisions[q.qid]

    return choice ? [t(choice.origin === 'timeout' ? 'prompt.clarify.timeoutSelection' : 'prompt.clarify.manualSelection',
      q.question, choice.label)] : []
  })

  return lines.length ? lines.join('\n') : null
}

/** A withdrawal closes only the card for the named server request. */
export function cancelServerRequest({ payload }: RequestCancel, sys: (text: string) => void): void {
  const id = payload?.id

  if (!id) {
    return
  }

  // Masked prompts need a notice when they disappear; clarify's tool result also surfaces its outcome.
  const timeoutNotice = promptTimeoutNotice(payload.method, payload.reason)

  if (timeoutNotice) {
    sys(timeoutNotice)
  }

  const report = clarifyTimeoutReport(payload)

  if (report !== null) {
    sys(report)
  }

  forgetServerRequest(id)
  patchOverlayState(prev => {
    const next = { ...prev }
    let changed = false

    for (const key of ['approval', 'clarify', ...SENSITIVE_PROMPTS] as const) {
      if (prev[key]?.requestId === id) {
        next[key] = null
        changed = true
      }
    }

    return changed ? next : prev
  })
}
