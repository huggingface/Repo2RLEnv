import Image from 'next/image';
import Link from 'next/link';
import { ArrowRight } from 'lucide-react';
import { version } from '@/lib/version';
import island from '../../../assets/island.webp';
import wordmark from '../../../assets/marks/wordmark.svg';
import { InstallCommand } from './install-command';
import styles from './hero.module.css';

export function Hero() {
  return (
    <section className={styles.hero}>
      <div className={styles.stage}>
        <Image className={styles.scene} src={island} alt="" preload />
        <div className={styles.copy}>
          <Link className={styles.release} href="/release_notes/HISTORY/">
            v{version} · Release notes <ArrowRight size={14} aria-hidden />
          </Link>
          <Image className={styles.wordmark} src={wordmark} alt="Repo2RLEnv" unoptimized />
          <h1>Build RL environments<br />for coding agents</h1>
          <div className={styles.actions}>
            <Link className={styles.start} href="/quickstart/">
              Get started <ArrowRight size={17} aria-hidden />
            </Link>
            <InstallCommand command="pip install repo2rlenv" />
          </div>
        </div>
      </div>
    </section>
  );
}
