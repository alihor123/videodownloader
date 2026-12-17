import type { PropsWithChildren } from 'react'
import styles from './MainPage.module.css'
import type { Platform, PlatformId } from '../../services/media.types'
import arrowIcon from '../../assets/icons/arrow-right.svg?raw'
import downloadIcon from '../../assets/icons/guide-download.svg?raw'
import linkIcon from '../../assets/icons/guide-link.svg?raw'
import qualityIcon from '../../assets/icons/guide-quality.svg?raw'
import instagramIcon from '../../assets/icons/platform-instagram.svg?raw'
import rutubeIcon from '../../assets/icons/platform-rutube.svg?raw'
import tiktokIcon from '../../assets/icons/platform-tiktok.svg?raw'
import twitterIcon from '../../assets/icons/platform-twitter.svg?raw'
import vkIcon from '../../assets/icons/platform-vk.svg?raw'
import youtubeIcon from '../../assets/icons/platform-youtube.svg?raw'

const platformIcons: Partial<Record<PlatformId, string>> = {
  youtube: youtubeIcon,
  rutube: rutubeIcon,
  vk: vkIcon,
  twitter: twitterIcon,
  tiktok: tiktokIcon,
  instagram: instagramIcon,
}

const SUPPORTED_PLATFORMS: Platform[] = [
  { id: 'youtube', name: 'YouTube' },
  { id: 'rutube', name: 'Rutube' },
  { id: 'vk', name: 'VK Видео' },
  { id: 'twitter', name: 'X / Twitter' },
  { id: 'tiktok', name: 'TikTok' },
  { id: 'instagram', name: 'Instagram' },
]

export function PlatformIcon({ platform }: { platform: PlatformId }) {
  const svg = platformIcons[platform]
  return svg ? (
    <span
      className={styles.platformIcon}
      aria-hidden="true"
      dangerouslySetInnerHTML={{ __html: svg }}
    />
  ) : null
}

export function PlatformBadge({ platform }: { platform: Platform }) {
  return (
    <div className={styles.platform}>
      <PlatformIcon platform={platform.id} />
      <span className={styles.platformName}>{platform.name}</span>
    </div>
  )
}

function GuideStep({ icon, title, children }: PropsWithChildren<{ icon: string; title: string }>) {
  return (
    <article className={styles.guideStep}>
      <span className={styles.guideStepIcon} aria-hidden="true" dangerouslySetInnerHTML={{ __html: icon }} />
      <div>
        <h2>{title}</h2>
        <p>{children}</p>
      </div>
    </article>
  )
}

function StepArrow() {
  return (
    <div className={styles.stepArrow} aria-hidden="true">
      <span dangerouslySetInnerHTML={{ __html: arrowIcon }} />
    </div>
  )
}

export default function ServiceGuide() {
  return (
    <section className={styles.guide} aria-labelledby="guide-title">
      <div className={styles.guideIntro}>
        <h1 id="guide-title">Скачать видео по ссылке</h1>
        <p>
          a4loader помогает скачать публичные видео с YouTube, Rutube, VK Видео, TikTok, Instagram и X / Twitter.
          Вставьте ссылку, выберите качество — подготовим файл для загрузки.
        </p>
      </div>
      <div className={styles.guideHeader}>
        <h2>Как скачать видео</h2>
      </div>
      <div className={styles.guideSteps}>
        <GuideStep icon={linkIcon} title="Скопируйте ссылку">
          Откройте видео, скопируйте ссылку и вставьте её в поле поиска.
        </GuideStep>
        <StepArrow />
        <GuideStep icon={qualityIcon} title="Выберите качество">
          Выберите видео со звуком, аудио или видео без звука, если оно доступно.
        </GuideStep>
        <StepArrow />
        <GuideStep icon={downloadIcon} title="Скачайте файл">
          Дождитесь подготовки — файл появится в загрузках браузера.
        </GuideStep>
      </div>
      <div className={styles.platformsHeader}>
        <h2>Доступные платформы</h2>
      </div>
      <div className={styles.platforms} aria-label="Поддерживаемые платформы">
        {SUPPORTED_PLATFORMS.map((platform) => (
          <PlatformBadge key={platform.id} platform={platform} />
        ))}
      </div>
      <p className={styles.guideNote}>Поддерживаются только публичные видео. Ролики с ограниченным доступом и возрастной плашкой скачать нельзя.</p>
    </section>
  )
}
