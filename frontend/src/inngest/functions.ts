import { NonRetriableError } from "inngest";
import { env } from "~/env";
import { inngest } from "./client";
import { db } from "~/server/db";
import { ListObjectsV2Command, S3Client } from "@aws-sdk/client-s3";

export const processVideo = inngest.createFunction(
  {
    id: "process-video",
    retries: 1,
    concurrency: {
      limit: 1,
      key: "event.data.userId",
    },
  },
  { event: "process-video-events" },
  async ({ event, step }) => {
    const { uploadedFileId } = event.data;

    try {
      const { userId, credits, s3Key } = await step.run(
        "check-credits",
        async () => {
          const uploadedFile = await db.uploadedFile.findUniqueOrThrow({
            where: {
              id: uploadedFileId,
            },
            select: {
              user: {
                select: {
                  id: true,
                  credits: true,
                },
              },
              s3Key: true,
            },
          });

          return {
            userId: uploadedFile.user.id,
            credits: uploadedFile.user.credits,
            s3Key: uploadedFile.s3Key,
          };
        },
      );

      if (credits > 0) {
        await step.run("set-status-processing", async () => {
          await db.uploadedFile.update({
            where: {
              id: uploadedFileId,
            },
            data: {
              status: "processing",
            },
          });
        });

        // 1. Ask Modal to start the job. Modal replies at once and works in the background,
        //    so no request has to stay open for the minutes the GPU work takes.
        const startResult = await step.run("call-modal-endpoint", async () => {
          try {
            const response = await fetch(env.PROCESS_VIDEO_ENDPOINT, {
              method: "POST",
              body: JSON.stringify({
                s3_key: s3Key,
                bucket: env.S3_BUCKET_NAME,
                uploaded_file_id: uploadedFileId,
                callback_url: new URL(
                  "/api/inngest-webhook",
                  env.BASE_URL,
                ).toString(),
              }),
              headers: {
                "Content-Type": "application/json",
                Authorization: `Bearer ${env.PROCESS_VIDEO_ENDPOINT_AUTH}`,
              },
            });

            const text = await response.text();

            return {
              status: response.status,
              body: text,
              success: response.ok,
            };
          } catch (error) {
            return {
              success: false,
              errorMessage:
                error instanceof Error ? error.message : String(error),
            };
          }
        });

        // If Modal could not start the job, stop here. The catch block below marks the upload "failed".
        // NonRetriableError: a retry would start a second, paid GPU run for the same error.
        if (!startResult.success) {
          const reason =
            "status" in startResult
              ? `Modal returned HTTP ${startResult.status}: ${startResult.body.slice(0, 300)}`
              : `Could not reach Modal: ${startResult.errorMessage}`;
          throw new NonRetriableError(reason);
        }

        // 2. Wait for Modal to report back through /api/inngest-webhook.
        //    Modal stops any job after 15 minutes, so 20 minutes is a safe upper bound.
        const completion = await step.waitForEvent("wait-for-modal", {
          event: "video/processing.completed",
          timeout: "20m",
          match: "data.uploadedFileId",
        });

        const outcome = completion?.data as
          | { status?: string; error?: string }
          | undefined;

        if (outcome?.status === "failed") {
          throw new NonRetriableError(
            `Modal job failed: ${outcome.error ?? "unknown error"}`,
          );
        }

        if (outcome?.status === "no_clips") {
          await step.run("set-status-no-clips", async () => {
            await db.uploadedFile.update({
              where: {
                id: uploadedFileId,
              },
              data: {
                status: "no clips",
              },
            });
          });
          return;
        }

        // 3. Success, or no reply within 20 minutes (e.g. local dev, where Modal can't reach
        //    localhost). Either way, S3 is the source of truth for which clips exist.
        const { clipsFound } = await step.run(
          "create-clips-in-db",
          async () => {
            const folderPrefix = s3Key.split("/")[0]!;

            const allKeys = await listS3ObjectsByPrefix(folderPrefix);

            const clipKeys = allKeys.filter(
              (key): key is string =>
                key !== undefined && !key.endsWith("original.mp4"),
            );

            if (clipKeys.length > 0) {
              await db.clip.createMany({
                data: clipKeys.map((clipKey) => ({
                  s3Key: clipKey,
                  uploadedFileId,
                  userId,
                })),
              });
            }

            return { clipsFound: clipKeys.length };
          },
        );

        if (clipsFound === 0) {
          throw new NonRetriableError(
            outcome
              ? "Modal reported success, but no clips were found in S3"
              : "No reply from Modal within 20 minutes, and no clips were found in S3",
          );
        }

        await step.run("deduct-credits", async () => {
          await db.user.update({
            where: {
              id: userId,
            },
            data: {
              credits: {
                decrement: Math.min(credits, clipsFound),
              },
            },
          });
        });

        await step.run("set-status-processed", async () => {
          await db.uploadedFile.update({
            where: {
              id: uploadedFileId,
            },
            data: {
              status: "processed",
            },
          });
        });
      } else {
        await step.run("set-status-no-credits", async () => {
          await db.uploadedFile.update({
            where: {
              id: uploadedFileId,
            },
            data: {
              status: "no credits",
            },
          });
        });
      }
    } catch (error: unknown) {
      await db.uploadedFile.update({
        where: {
          id: uploadedFileId,
        },
        data: {
          status: "failed",
        },
      });
      throw error; // Re-throw to let Inngest handle retries
    }
  },
);

async function listS3ObjectsByPrefix(prefix: string) {
  const s3Client = new S3Client({
    region: env.AWS_REGION,
    credentials: {
      accessKeyId: env.AWS_ACCESS_KEY_ID,
      secretAccessKey: env.AWS_SECRET_ACCESS_KEY,
    },
  });

  const listCommand = new ListObjectsV2Command({
    Bucket: env.S3_BUCKET_NAME,
    Prefix: prefix,
  });

  const response = await s3Client.send(listCommand);
  return response.Contents?.map((item) => item.Key).filter(Boolean) ?? [];
}
