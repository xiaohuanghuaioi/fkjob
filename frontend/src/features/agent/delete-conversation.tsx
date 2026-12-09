import { LoaderCircle } from 'lucide-react';

import { Button } from '@/components/ui/button';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';

import type { Conversation } from '@shared/types';

export function DeleteConversationDialog({
  conversation,
  pending,
  onClose,
  onDelete,
}: {
  conversation: Conversation | null;
  pending: boolean;
  onClose: () => void;
  onDelete: () => void;
}) {
  return (
    <Dialog
      open={!!conversation}
      onOpenChange={open => {
        if (!open && !pending) onClose();
      }}
    >
      <DialogContent showCloseButton={!pending}>
        <DialogHeader>
          <DialogTitle>删除对话？</DialogTitle>
          <DialogDescription>
            将删除「{conversation?.title || '求职会话'}
            」的对话记录，并停止未完成的任务。 已发送的消息和投递不会撤回。
          </DialogDescription>
        </DialogHeader>
        <DialogFooter>
          <Button variant="outline" disabled={pending} onClick={onClose} autoFocus>
            取消
          </Button>
          <Button variant="destructive" disabled={pending} onClick={onDelete}>
            {pending ? (
              <LoaderCircle data-icon="inline-start" className="animate-spin" />
            ) : null}
            {pending ? '正在删除…' : '删除'}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
