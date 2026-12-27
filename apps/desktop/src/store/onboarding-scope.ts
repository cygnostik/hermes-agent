import { LOCAL_CONNECTION_ID } from '@hermes/shared'
import { PROFILE_ID_ARG_RE } from '@hermes/shared/profile-id'

import { getApiRequestConnection, getApiRequestProfile, type ProfileScope } from '@/hermes'
import { translateNow } from '@/i18n'
import { connectionMachineName, isMachineDisplayName } from '@/lib/machine-label'
import { isBrowserHostedDesktop } from '@/lib/platform'
import { RECONNECT_ATTEMPT_TIMEOUT_MS, withTimeout } from '@/lib/with-timeout'
import { $connectionsRegistry } from '@/store/connection-registry-state'
import { $fleetRoster, agentBackendProfile } from '@/store/fleet-roster'
import { requestGatewayForAgent } from '@/store/gateway'
import type { OAuthProvider } from '@/types/hermes'

export interface OnboardingScope {
  connectionId?: null | string
  profile?: null | string
}

/** Capture both halves once. An absent connection keeps legacy per-profile
 * routing; it must not acquire a different ambient registry owner later.
 * A blank profile is normalized to null: REST writes then carry no profile
 * (the backend's launch home), and readiness must omit it the same way. */
export function captureOnboardingScope(scope?: ProfileScope): OnboardingScope {
  const captured =
    scope && typeof scope === 'object'
      ? scope
      : { connectionId: getApiRequestConnection(), profile: scope === undefined ? getApiRequestProfile() : scope }

  return { connectionId: captured.connectionId ?? null, profile: captured.profile?.trim() || null }
}

/** Snapshot the terminal instructions with the same owner that will verify the login. */
export function externalSignInStep(provider: OAuthProvider, scope?: OnboardingScope) {
  const connectionId = scope?.connectionId ?? null
  const registry = $connectionsRegistry.get()
  const connection = registry?.connections.find(row => row.id === connectionId)
  const roster = $fleetRoster.get()
  const remote = connectionId && connectionId !== LOCAL_CONNECTION_ID
  // A missing SSH row can hide a pinned backend profile. Never turn its Desktop alias into a CLI flag.
  const profile =
    scope?.profile &&
    agentBackendProfile({ connectionId, profile: scope.profile }, roster, connection ? registry : null)
  const label = connectionMachineName({
    connectionId,
    connections: registry?.connections,
    isActiveConnection: false,
    sources: roster?.sources
  })?.trim()
  const named =
    label &&
    isMachineDisplayName(label) &&
    label !== connectionId &&
    !(connection?.tokenPreview && label.includes(connection.tokenPreview))
  const fallback = remote
    ? 'settings.gateway.remoteTitle'
    : connectionId === LOCAL_CONNECTION_ID && !isBrowserHostedDesktop()
      ? 'commandCenter.thisDevice'
      : 'settings.gateway.webappHostTitle'
  const machine = named ? label : translateNow(fallback)
  const terminal = translateNow('onboarding.terminalOn', machine) + (profile ? ` · ${profile}` : '')

  // Older gateways return a bare Hermes command. Leave scoped commands and other CLIs alone.
  if (scope?.profile && /^hermes (?:auth add [a-z0-9_-]+(?: --type oauth)?|model)$/.test(provider.cli_command)) {
    if (!profile || !PROFILE_ID_ARG_RE.test(profile)) {
      return { status: 'error' as const, provider, message: translateNow('notifications.errors.gatewayNotConnected') }
    }
    provider = { ...provider, cli_command: provider.cli_command.replace(/^hermes /, `hermes -p ${profile} `) }
  }
  return { status: 'external_pending' as const, copied: false, provider, terminal }
}

/** Desktop profile keys can be SSH aliases. Only shared descriptors interpret
 * them as backend request scopes; dedicated backends already own their home. */
export async function requestOnboardingGateway<T>(
  scope: OnboardingScope,
  method: string,
  params: Record<string, unknown> = {}
): Promise<T> {
  // `default` is only the Desktop routing key for the launch home here.
  const profile = scope.profile || 'default'
  const desktop = window.hermesDesktop

  if (scope.connectionId && !desktop.getConnectionFor) {
    throw new Error('This Desktop build cannot dial registry connections. Update Hermes Desktop.')
  }

  const connection = await withTimeout(
    scope.connectionId
      ? desktop.getConnectionFor!({ connectionId: scope.connectionId, profile })
      : desktop.getConnection(profile),
    RECONNECT_ATTEMPT_TIMEOUT_MS,
    `Timed out resolving provider setup for "${profile}"`
  )

  const routedParams = { ...params }

  delete routedParams.profile

  if (scope.profile && (connection.sharedPrimary || connection.sharedRemote)) {
    routedParams.profile = scope.profile
  }

  return requestGatewayForAgent<T>(scope.connectionId ?? null, profile, method, routedParams)
}
