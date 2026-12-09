import { useQuery } from '@tanstack/react-query';
import {
  Check,
  CircleAlert,
  Globe,
  LoaderCircle,
  QrCode,
  RefreshCw,
  Unplug,
} from 'lucide-react';

import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Checkbox } from '@/components/ui/checkbox';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { Field, FieldDescription, FieldGroup, FieldLabel } from '@/components/ui/field';
import { Separator } from '@/components/ui/separator';
import { api } from '@/lib/api';

import type { BossConnection, Command, Dashboard } from '@shared/types';

import type { Act } from '../agent/use-agent';

export function BossConnectionDialog({
  open,
  onOpenChange,
  data,
  streamConnected,
  act,
  pending,
  onUse,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  data: Dashboard;
  streamConnected: boolean;
  act: Act;
  pending: boolean;
  onUse: () => void;
}) {
  const connection = useQuery({
    queryKey: ['boss-connection'],
    queryFn: ({ signal }) =>
      api<BossConnection>('/connectors/boss', undefined, 'GET', signal),
    enabled: open,
    staleTime: Infinity,
    refetchOnWindowFocus: false,
    refetchInterval: query =>
      open && !streamConnected
        ? ['opening', 'checking', 'waiting_login', 'verification_required'].includes(
            query.state.data?.status || '',
          )
          ? 2000
          : 15000
        : false,
  });
  const commands = useQuery({
    queryKey: ['commands'],
    queryFn: ({ signal }) =>
      api<{ commands: Command[] }>(
        '/commands?writesOnly=true',
        undefined,
        'GET',
        signal,
      ),
    enabled: open,
    refetchOnWindowFocus: false,
    refetchInterval: open && !streamConnected ? 15000 : false,
  });
  const { bridge } = data;
  const state = connection.data;
  const connected = !!state?.connected && !connection.isError;
  const ready = connected && state?.ready !== false;
  const opening = state?.status === 'opening';
  const checking = state?.status === 'checking';
  const unavailable = state?.status === 'page_unavailable';
  const verification = state?.status === 'verification_required';
  const accessPaused = state?.status === 'access_paused';
  const waiting =
    state?.status === 'waiting_login' || state?.status === 'verification_required';
  const browser = state?.transport === 'browser';
  const uncertain = commands.data?.commands.filter(c => c.status === 'uncertain') ?? [];
  const connect = () => void act('/connectors/boss/connect');
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="connection-dialog">
        <DialogHeader>
          <DialogTitle>
            {accessPaused
              ? 'BOSS 访问保护'
              : connected
                ? '管理 BOSS 直聘连接'
                : '连接 BOSS 直聘'}
          </DialogTitle>
          <DialogDescription>
            {accessPaused
              ? '自动访问已停止，等待平台恢复后手动核实。'
              : '首次在弹出的窗口登录，以后自动复用登录状态。'}
          </DialogDescription>
        </DialogHeader>
        <div className="boss-connect-hero">
          <div className="boss-connect-symbol">
            {unavailable || accessPaused ? (
              <CircleAlert />
            ) : connected ? (
              <Check />
            ) : opening || checking ? (
              <LoaderCircle className="animate-spin" />
            ) : waiting ? (
              <QrCode />
            ) : (
              <Globe />
            )}
          </div>
          <div role="status" aria-live="polite">
            <h3>
              {connection.isError
                ? '暂时无法检查连接'
                : accessPaused
                  ? 'BOSS 访问保护已暂停任务'
                  : unavailable
                    ? 'BOSS 页面待恢复'
                    : connected
                      ? ready
                        ? 'BOSS 已连接'
                        : '已登录，页面待恢复'
                      : opening
                        ? '正在打开浏览器…'
                        : checking
                          ? '正在核实页面状态…'
                          : verification
                            ? '请在 BOSS 窗口完成验证'
                            : waiting
                              ? '请在 BOSS 窗口扫码或登录'
                              : state?.status === 'closed'
                                ? 'BOSS 窗口已关闭'
                                : state?.status === 'error'
                                  ? '连接未完成'
                                  : '点击一次，打开 BOSS 登录'}
            </h3>
            <p>{state?.message || '系统会自动打开登录窗口，登录完成后自动连接。'}</p>
          </div>
          <Badge variant="outline">
            {accessPaused
              ? '访问已暂停'
              : unavailable
                ? '等待恢复'
                : connected
                  ? ready
                    ? '已连接'
                    : '读取暂停'
                  : opening
                    ? '正在打开'
                    : checking
                      ? '正在核实'
                      : verification
                        ? '等待验证'
                        : waiting
                          ? '等待登录'
                          : '未连接'}
          </Badge>
        </div>
        {connection.isError ? (
          <Alert variant="destructive">
            <AlertTitle>连接检查失败</AlertTitle>
            <AlertDescription>
              请检查本地后端是否已启动，再点击连接重试。
            </AlertDescription>
          </Alert>
        ) : null}
        {state?.pageProblem && !accessPaused ? (
          <Alert>
            <AlertTitle>任务页面读取已暂停</AlertTitle>
            <AlertDescription>
              {state.pageProblem.message}。请查看 BOSS
              的操作标签页，处理后在对话中点击继续。
            </AlertDescription>
          </Alert>
        ) : null}
        {connected ? (
          <>
            {browser ? (
              <FieldGroup>
                <Field orientation="horizontal">
                  <Checkbox
                    id="boss-send-permission"
                    checked={state.armed}
                    disabled={pending || !ready}
                    onCheckedChange={armed =>
                      void act('/connectors/boss/permission', {
                        armed: !!armed,
                      })
                    }
                  />
                  <div className="flex flex-col gap-2">
                    <FieldLabel htmlFor="boss-send-permission">
                      允许发送招呼和投递简历
                    </FieldLabel>
                    <FieldDescription>
                      {state.armed
                        ? '已允许发送；只执行你在对话中发起的联系与投递操作。'
                        : '浏览器已连接，发送权限尚未开启。开启后，再点击联系或投递。'}
                    </FieldDescription>
                  </div>
                </Field>
              </FieldGroup>
            ) : (
              <p className="muted-note">
                当前使用已连接的浏览器扩展。发送权限：
                {bridge.armed ? '已开启' : '未开启，请在扩展中设置'}。
              </p>
            )}
            <div className="inline-actions">
              <Button onClick={onUse}>在对话中使用</Button>
              {browser ? (
                <Button variant="outline" disabled={pending} onClick={connect}>
                  打开 BOSS 窗口
                </Button>
              ) : null}
              <Button
                variant="outline"
                disabled={pending || !ready}
                onClick={() => void act('/monitor', {}, '已排队检查招聘方回复')}
              >
                <RefreshCw data-icon="inline-start" />
                检查回复
              </Button>
              {browser ? (
                <Button
                  variant="ghost"
                  disabled={pending}
                  onClick={() =>
                    void act('/connectors/boss/disconnect', {}, '已断开连接')
                  }
                >
                  <Unplug data-icon="inline-start" />
                  断开连接
                </Button>
              ) : null}
            </div>
          </>
        ) : (
          <>
            <p className="boss-connect-explanation">
              {accessPaused
                ? '自动读取、发送和重试均已停止。如果 BOSS 已恢复正常，可手动检测同步状态；检测通过不会自动续发旧队列。'
                : unavailable
                  ? '请打开 BOSS 窗口恢复页面；页面可用后会自动更新状态，再回到对话继续任务。'
                  : checking
                    ? '页面加载期间暂停执行任务，完成核实后自动更新连接状态。'
                    : verification
                      ? '请在原窗口完成 BOSS 的安全验证，再回到对话继续任务。'
                      : waiting
                        ? '登录完成后，这里会自动变为「已连接」，不用复制配对码。'
                        : '点击下方按钮，系统会打开专用的 BOSS 浏览器窗口。第一次扫码或账号登录，后续连接会记住你的登录状态。'}
            </p>
            <Button
              size="lg"
              disabled={pending || opening}
              onClick={
                accessPaused
                  ? () =>
                      void (state?.canRecheck
                        ? act('/connectors/boss/recheck')
                        : act('/connectors/boss/recheck', {
                            userConfirmedRestored: true,
                          }))
                  : connect
              }
            >
              {opening || pending ? (
                <LoaderCircle data-icon="inline-start" className="animate-spin" />
              ) : (
                <Globe data-icon="inline-start" />
              )}
              {accessPaused
                ? state?.canRecheck
                  ? '手动检测是否恢复'
                  : '账号已恢复，检测一次'
                : opening
                  ? '正在打开 BOSS…'
                  : unavailable
                    ? '打开 BOSS 窗口'
                    : checking || verification
                      ? '查看 BOSS 窗口'
                      : waiting
                        ? '打开登录窗口'
                        : '一键连接 BOSS'}
            </Button>
          </>
        )}
        <p className="muted-note">
          {accessPaused
            ? '恢复后需要手动继续任务并重新开启发送权限，旧队列不会自动续发。'
            : '登录状态只保存在这台电脑。关闭 BOSS 窗口会断开连接，下次点击即可重新打开。'}
        </p>
        {commands.isError ? (
          <Alert variant="destructive">
            <AlertTitle>待核实操作加载失败</AlertTitle>
            <AlertDescription>请稍后重试，或关闭后重新打开连接窗口。</AlertDescription>
          </Alert>
        ) : null}
        {uncertain.length > 0 ? (
          <>
            <Separator />
            <h3>待核实的操作</h3>
            <p className="muted-note">
              请先查看平台实际发送结果，再核实动作，避免重复发送。
            </p>
            {uncertain.map(c => (
              <div className="uncertain-command" key={c.id}>
                <p>
                  {c.type === 'greet' ? '发送招呼' : '投递附件'} ·{' '}
                  {data.jobs.find(j => j.id === c.jobId)?.title || c.id}
                </p>
                <div className="inline-actions">
                  <Button
                    size="sm"
                    variant="outline"
                    disabled={pending}
                    onClick={() =>
                      void act(
                        '/commands/' + c.id + '/resolve',
                        { outcome: 'sent' },
                        '已记录为发送成功',
                      )
                    }
                  >
                    已在平台发出
                  </Button>
                  <Button
                    size="sm"
                    variant="outline"
                    disabled={pending}
                    onClick={() =>
                      void act(
                        '/commands/' + c.id + '/resolve',
                        { outcome: 'not_sent' },
                        '已释放名额，可重新操作',
                      )
                    }
                  >
                    确认没有发出
                  </Button>
                </div>
              </div>
            ))}
          </>
        ) : null}
      </DialogContent>
    </Dialog>
  );
}
