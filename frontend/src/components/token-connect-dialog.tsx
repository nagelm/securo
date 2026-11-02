import { useEffect, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { useQueryClient } from '@tanstack/react-query'
import axios from 'axios'
import { useAuth } from '@/contexts/auth-context'
import { useQuotaNotice } from '@/hooks/use-quota'
import { connections } from '@/lib/api'
import { isGatewayTimeout, waitForNewConnection } from '@/lib/await-new-connection'
import { invalidateSyncedRecords } from '@/lib/invalidate-queries'
import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { ExternalLink } from 'lucide-react'
import { toast } from 'sonner'

interface TokenConnectDialogProps {
  open: boolean
  onClose: () => void
  provider: string
  supportsAssetSync?: boolean
  reconnectConnectionId?: string
}

const PROVIDER_BRIDGE_URLS: Record<string, string> = {
  simplefin: 'https://bridge.simplefin.org/simplefin/create',
  akahu: 'https://my.akahu.nz/developers',
}

// Where a provider's user fixes a connection the provider itself lost (e.g.
// a bank Akahu can no longer reach); offered only when reconnecting.
const PROVIDER_RECONNECT_URLS: Record<string, string> = {
  akahu: 'https://my.akahu.nz/connections',
}

// Providers whose credentials are several separate tokens rather than one
// setup token. Each field is a single-line input; the values are joined with a
// space for the provider, which picks them apart by their prefixes.
const PROVIDER_TOKEN_FIELDS: Record<string, { key: string; placeholder: string }[]> = {
  akahu: [
    { key: 'userToken', placeholder: 'user_token_…' },
    { key: 'appToken', placeholder: 'app_token_…' },
  ],
}

export function TokenConnectDialog({
  open,
  onClose,
  provider,
  supportsAssetSync = false,
  reconnectConnectionId,
}: TokenConnectDialogProps) {
  const { t } = useTranslation()
  const { user } = useAuth()
  const quotaNotice = useQuotaNotice()
  const queryClient = useQueryClient()
  const [token, setToken] = useState('')
  const [fieldValues, setFieldValues] = useState<Record<string, string>>({})
  const [submitting, setSubmitting] = useState(false)
  const [syncAssets, setSyncAssets] = useState(true)

  useEffect(() => {
    if (!open) {
      setToken('')
      setFieldValues({})
      setSubmitting(false)
      setSyncAssets(true)
    }
  }, [open])

  const bridgeUrl = PROVIDER_BRIDGE_URLS[provider]
  const reconnectUrl = PROVIDER_RECONNECT_URLS[provider]
  const i18nKey = `accounts.tokenConnect.${provider}`
  const isReconnect = Boolean(reconnectConnectionId)
  const tokenFields = PROVIDER_TOKEN_FIELDS[provider]
  const code = tokenFields
    ? tokenFields.map((f) => (fieldValues[f.key] ?? '').trim()).join(' ')
    : token.trim()
  const complete = tokenFields
    ? tokenFields.every((f) => (fieldValues[f.key] ?? '').trim())
    : Boolean(token.trim())

  const handleSubmit = async () => {
    if (!complete) return
    setSubmitting(true)
    const onConnected = () => {
      invalidateSyncedRecords(queryClient)
      toast.success(t(isReconnect ? 'accounts.reconnected' : 'accounts.connected'))
      onClose()
    }
    // Connections that already exist, so a slow import that outlasts a proxy
    // timeout can still be recognised when it lands.
    const userId = user?.id
    const knownIds = isReconnect || !userId
      ? null
      : await connections.list().then(
          (list) => new Set(list.map((c) => c.id)),
          () => null,
        )
    try {
      await connections.handleCallback(
        code,
        provider,
        undefined,
        supportsAssetSync && !isReconnect ? { sync_assets: syncAssets } : undefined,
        reconnectConnectionId,
      )
      onConnected()
    } catch (err) {
      if (knownIds && isGatewayTimeout(err) && userId && (await waitForNewConnection(provider, knownIds, userId))) {
        onConnected()
        return
      }
      if (quotaNotice.handle(err)) return
      const detail =
        axios.isAxiosError(err) && err.response?.data?.detail
          ? typeof err.response.data.detail === 'string'
            ? err.response.data.detail
            : err.response.data.detail.message
          : null
      toast.error(detail || t('accounts.connectError'))
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <Dialog open={open} onOpenChange={(v) => !v && !submitting && onClose()}>
      <DialogContent className="sm:max-w-md">
        <DialogHeader>
          <DialogTitle>
            {isReconnect
              ? t(`${i18nKey}.reconnectTitle`, t('accounts.tokenConnect.reconnectTitle'))
              : t(`${i18nKey}.title`, t('accounts.tokenConnect.defaultTitle'))}
          </DialogTitle>
          <p className="text-sm text-muted-foreground">
            {isReconnect
              ? t(`${i18nKey}.reconnectDescription`, t('accounts.tokenConnect.reconnectDescription'))
              : t(`${i18nKey}.description`, t('accounts.tokenConnect.defaultDescription'))}
          </p>
        </DialogHeader>

        {isReconnect && reconnectUrl && (
          <Button asChild variant="outline" className="w-full justify-between">
            <a href={reconnectUrl} target="_blank" rel="noreferrer">
              <span>{t(`${i18nKey}.openConnections`)}</span>
              <ExternalLink size={14} />
            </a>
          </Button>
        )}

        {bridgeUrl && (
          <Button asChild variant="outline" className="w-full justify-between">
            <a href={bridgeUrl} target="_blank" rel="noreferrer">
              <span>{t(`${i18nKey}.openBridge`, t('accounts.tokenConnect.openBridge'))}</span>
              <ExternalLink size={14} />
            </a>
          </Button>
        )}

        {supportsAssetSync && !isReconnect && (
          <div className="flex items-start justify-between gap-4 rounded-lg border border-border p-3">
            <div className="space-y-1">
              <label htmlFor="token-sync-assets" className="text-sm font-medium text-foreground">
                {t('connections.syncAssets')}
              </label>
              <p className="text-xs text-muted-foreground">{t('connections.syncAssetsHint')}</p>
            </div>
            <input
              id="token-sync-assets"
              type="checkbox"
              checked={syncAssets}
              onChange={(e) => setSyncAssets(e.target.checked)}
              className="mt-1 h-4 w-4 rounded border-border text-primary focus:ring-primary"
              disabled={submitting}
            />
          </div>
        )}

        {tokenFields ? (
          <div className="space-y-3">
            {tokenFields.map((field) => (
              <div key={field.key} className="space-y-1.5">
                <label className="text-sm font-medium" htmlFor={`securo-token-${field.key}`}>
                  {t(`${i18nKey}.${field.key}Label`)}
                </label>
                <Input
                  id={`securo-token-${field.key}`}
                  type="password"
                  className="font-mono"
                  placeholder={field.placeholder}
                  value={fieldValues[field.key] ?? ''}
                  onChange={(e) => setFieldValues((v) => ({ ...v, [field.key]: e.target.value }))}
                  spellCheck={false}
                  autoComplete="off"
                  disabled={submitting}
                />
              </div>
            ))}
            <p className="text-xs text-muted-foreground">
              {t(`${i18nKey}.tokenHelp`, t('accounts.tokenConnect.tokenHelp'))}
            </p>
          </div>
        ) : (
        <div className="space-y-1.5">
          <label className="text-sm font-medium" htmlFor="securo-token-input">
            {t(`${i18nKey}.tokenLabel`, t('accounts.tokenConnect.tokenLabel'))}
          </label>
          <textarea
            id="securo-token-input"
            className="w-full min-h-[110px] rounded-md border border-input bg-card px-3 py-2 text-sm font-mono resize-y focus:outline-none focus:ring-2 focus:ring-ring focus:ring-offset-0"
            placeholder={t('accounts.tokenConnect.tokenPlaceholder')}
            value={token}
            onChange={(e) => setToken(e.target.value)}
            spellCheck={false}
            autoComplete="off"
            disabled={submitting}
          />
          <p className="text-xs text-muted-foreground">
            {submitting && !isReconnect
              ? t('accounts.oauthCallback.linking')
              : t(`${i18nKey}.tokenHelp`, t('accounts.tokenConnect.tokenHelp'))}
          </p>
        </div>
        )}

        <DialogFooter>
          <Button variant="outline" onClick={onClose} disabled={submitting}>
            {t('common.cancel')}
          </Button>
          <Button onClick={handleSubmit} disabled={!complete || submitting}>
            {submitting
              ? t('accounts.tokenConnect.connecting')
              : t(isReconnect ? 'accounts.tokenConnect.reconnect' : 'accounts.tokenConnect.connect')}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
