import { useState } from 'react';

import { Monitor, Moon, Sun } from 'lucide-react';

import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Checkbox } from '@/components/ui/checkbox';
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogDescription,
} from '@/components/ui/dialog';
import { Field, FieldGroup, FieldLabel, FieldDescription } from '@/components/ui/field';
import { Input } from '@/components/ui/input';
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs';
import { ToggleGroup, ToggleGroupItem } from '@/components/ui/toggle-group';
import type { ThemeMode } from '@/lib/theme';

import type { Dashboard } from '@shared/types';

import { platformQuotaText } from './quota';
import type { Act } from './use-agent';

export function SettingsDialog({
  open,
  onClose,
  data,
  theme,
  onTheme,
  act,
  pending,
}: {
  open: boolean;
  onClose: () => void;
  data: Dashboard;
  theme: ThemeMode;
  onTheme: (v: ThemeMode) => void;
  act: Act;
  pending: boolean;
}) {
  return (
    <Dialog
      open={open}
      onOpenChange={v => {
        if (!v) onClose();
      }}
    >
      <DialogContent className="settings-dialog">
        <DialogHeader className="sr-only">
          <DialogTitle>设置</DialogTitle>
          <DialogDescription>外观、模型与求职偏好</DialogDescription>
        </DialogHeader>
        <SettingsBody
          data={data}
          theme={theme}
          onTheme={onTheme}
          act={act}
          pending={pending}
        />
      </DialogContent>
    </Dialog>
  );
}

function SettingsBody({
  data,
  theme,
  onTheme,
  act,
  pending,
}: {
  data: Dashboard;
  theme: ThemeMode;
  onTheme: (v: ThemeMode) => void;
  act: Act;
  pending: boolean;
}) {
  const [settings, setSettings] = useState(data.settings);
  const [key, setKey] = useState('');
  const endpoint = settings.baseUrl.trim().replace(/\/+$/, '');
  const isArk = endpoint.startsWith('https://ark.cn-beijing.volces.com/');
  const responses =
    endpoint.endsWith('/responses') ||
    (isArk && !endpoint.endsWith('/chat/completions'));
  const unsavedModel =
    settings.baseUrl !== data.settings.baseUrl ||
    settings.model !== data.settings.model ||
    !!key.trim();
  const changedHost = (() => {
    try {
      return new URL(settings.baseUrl).host !== new URL(data.settings.baseUrl).host;
    } catch {
      return false;
    }
  })();
  const save = async () => {
    const result = await act(
      '/settings',
      {
        dailyBudget: settings.dailyBudget,
        monitorReplies: false,
        autoPrepareResume: settings.autoPrepareResume,
        searchBatchReview: settings.searchBatchReview ?? false,
        baseUrl: settings.baseUrl,
        model: settings.model,
        ...(key.trim() ? { apiKey: key.trim() } : {}),
      },
      '设置已保存',
    );
    if (result) setKey('');
  };
  return (
    <Tabs defaultValue="general" orientation="vertical" className="settings-layout">
      <TabsList className="settings-nav" aria-label="设置分类">
        <TabsTrigger value="general">通用</TabsTrigger>
        <TabsTrigger value="appearance">外观</TabsTrigger>
        <TabsTrigger value="model">模型</TabsTrigger>
      </TabsList>
      <TabsContent value="general" className="settings-tab">
        <FieldGroup>
          <Field>
            <FieldLabel htmlFor="daily-budget">每日联系上限</FieldLabel>
            <Input
              type="number"
              id="daily-budget"
              min={1}
              max={150}
              value={settings.dailyBudget}
              onChange={e =>
                setSettings({ ...settings, dailyBudget: Number(e.target.value) })
              }
            />
            <FieldDescription>
              本地每日预算最多 150 位，同一招聘方去重。本工具今日已确认发送{' '}
              {data.quota.confirmed ?? data.quota.used} 条招呼，待核实{' '}
              {data.quota.uncertain ?? 0} 条，排队 {data.quota.reserved}{' '}
              条；当前估算可排队 {data.quota.remaining}
              。待核实占用预留名额，不计为发送成功。
            </FieldDescription>
            <FieldDescription>{platformQuotaText(data.quota)}</FieldDescription>
          </Field>
          <Field orientation="horizontal">
            <Checkbox
              id="search-batch-review"
              checked={settings.searchBatchReview ?? false}
              onCheckedChange={v =>
                setSettings({ ...settings, searchBatchReview: !!v })
              }
            />
            <FieldLabel htmlFor="search-batch-review">
              BOSS 每批新岗位先让我确认
            </FieldLabel>
          </Field>
          <FieldDescription>
            搜索列表返回一批候选后暂停，确认保留再读取完整 JD；关闭后自动继续。
          </FieldDescription>
          <Field orientation="horizontal">
            <Checkbox
              id="auto-resume"
              checked={settings.autoPrepareResume}
              onCheckedChange={v =>
                setSettings({ ...settings, autoPrepareResume: !!v })
              }
            />
            <FieldLabel htmlFor="auto-resume">招聘方索要简历后自动准备</FieldLabel>
          </Field>
          <Button disabled={pending} onClick={() => void save()}>
            保存设置
          </Button>
        </FieldGroup>
      </TabsContent>
      <TabsContent value="appearance" className="settings-tab">
        <FieldGroup>
          <Field>
            <FieldLabel>主题</FieldLabel>
            <ToggleGroup
              className="settings-theme-options"
              variant="outline"
              spacing={1}
              value={[theme]}
              onValueChange={v => {
                if (v[0]) onTheme(v[0] as ThemeMode);
              }}
              aria-label="选择外观"
            >
              <ToggleGroupItem value="system">
                <Monitor data-icon="inline-start" />
                系统
              </ToggleGroupItem>
              <ToggleGroupItem value="light">
                <Sun data-icon="inline-start" />
                浅色
              </ToggleGroupItem>
              <ToggleGroupItem value="dark">
                <Moon data-icon="inline-start" />
                深色
              </ToggleGroupItem>
            </ToggleGroup>
            <FieldDescription>
              选择后立即生效并自动保存。“系统”会跟随设备的明暗模式。
            </FieldDescription>
          </Field>
        </FieldGroup>
      </TabsContent>
      <TabsContent value="model" className="settings-tab">
        <FieldGroup>
          <Field>
            <FieldLabel htmlFor="model-url">API 地址</FieldLabel>
            <Input
              id="model-url"
              value={settings.baseUrl}
              onChange={e => setSettings({ ...settings, baseUrl: e.target.value })}
              placeholder="https://ark.cn-beijing.volces.com/api/v3/responses"
            />
            <FieldDescription>
              {responses
                ? '已识别 Responses 接口。'
                : '支持 Chat Completions 和 Responses 接口。'}
              可填写完整接口地址。
            </FieldDescription>
          </Field>
          <Field>
            <FieldLabel htmlFor="model-name">模型 ID</FieldLabel>
            <Input
              id="model-name"
              value={settings.model}
              onChange={e => setSettings({ ...settings, model: e.target.value })}
              placeholder={isArk ? '方舟模型 ID 或推理接入点 ep-…' : '模型名称'}
            />
            {isArk ? (
              <FieldDescription>
                填写方舟控制台提供的模型 ID 或推理接入点 ID，所选模型需支持工具调用。
              </FieldDescription>
            ) : null}
          </Field>
          <Field>
            <FieldLabel htmlFor="model-key">
              API Key
              {data.settings.hasApiKey && !changedHost ? (
                <Badge variant="secondary">已保存</Badge>
              ) : null}
            </FieldLabel>
            <Input
              id="model-key"
              type="password"
              autoComplete="new-password"
              value={key}
              onChange={e => setKey(e.target.value)}
              placeholder={
                data.settings.hasApiKey && !changedHost
                  ? '留空保留已有密钥'
                  : '填写当前服务的 API Key'
              }
            />
            <FieldDescription>
              Key 加密保存在本机。更换服务地址时需填写该服务的 Key。
            </FieldDescription>
          </Field>
          <div className="inline-actions">
            <Button
              disabled={pending || !settings.model.trim() || !settings.baseUrl.trim()}
              onClick={() => void save()}
            >
              保存模型
            </Button>
            <Button
              variant="outline"
              disabled={pending || !data.settings.hasApiKey || unsavedModel}
              onClick={() =>
                void act('/settings/test', {}, 'JSON 输出与工具调用测试通过')
              }
            >
              测试已保存的模型
            </Button>
            {data.settings.hasApiKey ? (
              <Button
                variant="ghost"
                disabled={pending}
                onClick={() =>
                  void act(
                    '/settings',
                    { ...settings, hasApiKey: undefined, apiKey: '' },
                    '已移除模型密钥',
                  )
                }
              >
                移除密钥
              </Button>
            ) : null}
          </div>
        </FieldGroup>
      </TabsContent>
    </Tabs>
  );
}
