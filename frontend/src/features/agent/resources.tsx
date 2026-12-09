import { RefreshCw } from 'lucide-react';

import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogDescription,
} from '@/components/ui/dialog';
import { ToggleGroup, ToggleGroupItem } from '@/components/ui/toggle-group';

import type { Dashboard, Fact } from '@shared/types';

import type { Act } from './use-agent';

export function ProfileDialog({
  open,
  onClose,
  data,
  act,
  pending,
}: {
  open: boolean;
  onClose: () => void;
  data: Dashboard;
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
      <DialogContent className="profile-dialog">
        <DialogHeader>
          <DialogTitle>我的经历</DialogTitle>
          <DialogDescription>
            {data.profile.name} · {data.profile.years} 年软件研发经验 ·{' '}
            {data.profile.facts.filter(f => f.status === 'confirmed').length}{' '}
            条已确认经历
          </DialogDescription>
        </DialogHeader>
        <div className="profile-scroll">
          <p className="muted-note">
            简历与招呼只引用已确认经历。来源变化后需要重新确认。
          </p>
          <Button
            variant="outline"
            size="sm"
            disabled={pending}
            onClick={() =>
              void act('/profile/reload', {}, '已重新读取来源，变化的经历请重新确认')
            }
          >
            <RefreshCw data-icon="inline-start" />
            重新读取来源
          </Button>
          <ProfileFacts facts={data.profile.facts} act={act} pending={pending} />
        </div>
      </DialogContent>
    </Dialog>
  );
}

export function ProfileFacts({
  facts,
  act,
  pending,
}: {
  facts: Fact[];
  act: Act;
  pending: boolean;
}) {
  return (
    <>
      {facts.map(f => (
        <article className="profile-fact" key={f.id}>
          <h3>
            {f.project}
            <Badge variant={f.status === 'confirmed' ? 'secondary' : 'outline'}>
              {f.status === 'confirmed'
                ? '已确认'
                : f.status === 'review'
                  ? '待核实'
                  : '不使用'}
            </Badge>
          </h3>
          <p>{f.text}</p>
          <details>
            <summary>查看原文依据</summary>
            <blockquote>{f.excerpt}</blockquote>
            <p className="source-path">{f.source}</p>
            <code>SHA256 {f.hash}</code>
          </details>
          <ToggleGroup
            disabled={pending}
            value={[f.status]}
            onValueChange={v => {
              if (v[0])
                void act(
                  '/profile/facts',
                  { id: f.id, status: v[0] as Fact['status'] },
                  '经历已更新，岗位匹配已重算',
                );
            }}
          >
            <ToggleGroupItem value="confirmed">确认使用</ToggleGroupItem>
            <ToggleGroupItem value="review">待核实</ToggleGroupItem>
            <ToggleGroupItem value="excluded">不使用</ToggleGroupItem>
          </ToggleGroup>
        </article>
      ))}
    </>
  );
}
