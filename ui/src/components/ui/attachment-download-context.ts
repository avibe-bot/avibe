import { createContext } from 'react';
import type { Attachment } from '@/lib/attachmentDownload';

export const AttachmentDownloadContext = createContext<((attachment: Attachment) => boolean) | null>(null);
