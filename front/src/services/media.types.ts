export type PlatformId = 'youtube' | 'rutube' | 'vk' | 'twitter' | 'tiktok' | 'instagram' | 'threads'

export type MediaTaskStatus =
  | 'queued'
  | 'running'
  | 'cancelling'
  | 'ready'
  | 'sending'
  | 'failed'
  | 'cancelled'
  | 'completed'

export interface Platform {
  id: PlatformId
  name: string
}

export interface MediaFormat {
  height: number
  kind: 'video' | 'audio' | 'video_only' | 'animation' | 'gallery'
  label: string
  ext: 'mp4' | 'm4a' | 'webm' | 'zip'
  size: string | null
  fast: boolean
}

export interface MediaInfo {
  url: string
  text?: string
  title: string | null
  uploader: string | null
  photo_count?: number
  attachment_count?: number
  duration: string | null
  views: string | null
  thumbnail: string | null
  platform: PlatformId
  platform_name: string
  formats: MediaFormat[]
}

export interface MediaTask {
  task_id: string
  status: MediaTaskStatus
  stage?: string
  message?: string | null
  progress?: number | null
  error?: string | null
  error_code?: number | null
  download_url?: string | null
  queue?: 'info' | 'fast' | 'file' | string | null
  queue_position?: number | null
  delivery_mode?: 'fast' | 'file' | string | null
}

export interface Operation {
  id: string
  controller: AbortController
}
