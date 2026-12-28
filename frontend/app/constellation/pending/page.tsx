"use client";

import { useRouter } from "next/navigation";
import { useEffect } from "react";

/** Lessons are approved at the top of /constellation; old links land there. */
export default function PendingLessonsPage() {
  const router = useRouter();
  useEffect(() => router.replace("/constellation"), [router]);
  return null;
}
