import { createContext, type ReactNode } from 'react';
import type { Attachment } from '@/lib/attachmentDownload';

export const AttachmentDownloadContext = createContext<{
  start: (attachment: Attachment) => boolean;
  chatOnly: boolean;
} | null>(null);

export const AttachmentDownloadStackContext = createContext<ReactNode>(null);
