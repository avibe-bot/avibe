import * as React from 'react';
import { useEffect, useRef } from 'react';
import { Navigate, useNavigate, useSearchParams } from 'react-router-dom';
import { useTranslation } from 'react-i18next';

import { useApi } from '@/context/ApiContext';
import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';
import { startPendingTopicCreate } from '@/lib/pendingTopicCreate';
import { useTopicListEnabled } from '@/lib/topicList/useTopicListEnabled';
import { readNewTopicAddress } from './newTopicPath';

/**
 * Legacy `/topics/new` entry: starts the same immediate create-and-open `/chat/<id>`
 * action that `+` performs, replacing this history entry so Back returns cleanly.
 */
export const RedirectNewTopic: React.FC = () => {
  const { t } = useTranslation();
  const api = useApi();
  const navigate = useNavigate();
  const topicListEnabled = useTopicListEnabled();
  const { capabilities } = useInstanceAuthorization();
  const [searchParams] = useSearchParams();
  const startedRef = useRef(false);

  const allowed = topicListEnabled && capabilities.can_chat;
  const { partner, projectId } = readNewTopicAddress(searchParams);

  useEffect(() => {
    if (!allowed || startedRef.current) return;
    startedRef.current = true;
    const entry = startPendingTopicCreate({
      api,
      partner,
      projectId,
      fallbackError: t('newSession.createFailed'),
      partnerGoneError: t('topics.new.partnerGone'),
    });
    navigate(`/chat/${encodeURIComponent(entry.id)}`, { replace: true });
  }, [allowed, api, navigate, partner, projectId, t]);

  if (!allowed) {
    return <Navigate to="/" replace />;
  }
  return null;
};
