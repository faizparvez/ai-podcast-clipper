// src/app/api/inngest-webhook/route.ts
import { inngest } from "~/inngest/client";
import { NextResponse } from "next/server";
import { env } from "~/env";

export async function POST(req: Request) {
  try {
    // Verify the request is from Modal (same token the site uses to call Modal)
    const authHeader = req.headers.get("authorization");
    if (authHeader !== `Bearer ${env.PROCESS_VIDEO_ENDPOINT_AUTH}`) {
      console.error("Unauthorized webhook attempt");
      return NextResponse.json({ error: "Unauthorized" }, { status: 401 });
    }

    const body = (await req.json()) as {
      uploaded_file_id?: string;
      status?: string;
      error?: string;
      clips_created?: number;
    };
    console.log("Webhook payload:", body);

    if (!body.uploaded_file_id) {
      return NextResponse.json(
        { error: "uploaded_file_id is required" },
        { status: 400 },
      );
    }

    // Wake up the Inngest job that is waiting for this upload
    await inngest.send({
      name: "video/processing.completed",
      data: {
        uploadedFileId: body.uploaded_file_id,
        status: body.status,
        error: body.error,
        clipsCreated: body.clips_created,
      },
    });

    return NextResponse.json({ success: true, received: true });
  } catch (error) {
    console.error("Webhook error:", error);
    return NextResponse.json(
      { error: "Internal server error", details: String(error) },
      { status: 500 },
    );
  }
}

// Add GET method for testing
export async function GET() {
  return NextResponse.json({
    status: "Webhook endpoint is working",
    method: "POST required",
  });
}
