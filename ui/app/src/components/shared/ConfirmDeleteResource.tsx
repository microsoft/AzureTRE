import { Dialog, DialogFooter, PrimaryButton, DefaultButton, DialogType, Spinner } from "@fluentui/react";
import React, { useContext, useState } from "react";
import { Resource } from "../../models/resource";
import { HttpMethod, ResultType, useAuthApiCall } from "../../hooks/useAuthApiCall";
import { WorkspaceContext } from "../../contexts/WorkspaceContext";
import { ResourceType } from "../../models/resourceType";
import { APIError } from "../../models/exceptions";
import { LoadingState } from "../../models/loadingState";
import { ExceptionLayout } from "./ExceptionLayout";
import { useAppDispatch } from "../../hooks/customReduxHooks";
import { addUpdateOperation } from "../shared/notifications/operationsSlice";
import { ApiEndpoint } from "../../models/apiEndpoints";
import { Operation, completedStates, failedStates } from "../../models/operation";
import { isVirtualMachineResource } from "./VMPowerButton";
import config from "../../config.json";

interface ConfirmDeleteProps {
  resource: Resource;
  onDismiss: () => void;
}

export const ConfirmDeleteResource: React.FunctionComponent<ConfirmDeleteProps> = (props) => {
  const apiCall = useAuthApiCall();
  const [apiError, setApiError] = useState({} as APIError);
  const [loading, setLoading] = useState(LoadingState.Ok);
  const workspaceCtx = useContext(WorkspaceContext);
  const dispatch = useAppDispatch();

  const wsAuth =
    props.resource.resourceType === ResourceType.WorkspaceService ||
    props.resource.resourceType === ResourceType.UserResource;

  const disableBeforeDelete = isVirtualMachineResource(props.resource) && props.resource.isEnabled;

  const deleteProps = {
    type: DialogType.normal,
    title: "Delete Resource?",
    closeButtonAriaLabel: "Close",
    subText: disableBeforeDelete
      ? `Are you sure you want to permanently delete ${props.resource.properties.display_name}? TRE will disable this VM first and delete it after the disable operation succeeds.`
      : `Are you sure you want to permanently delete ${props.resource.properties.display_name}?`,
  };

  const dialogStyles = { main: { maxWidth: 450 } };
  const modalProps = {
    titleAriaId: "labelId",
    subtitleAriaId: "subTextId",
    isBlocking: true,
    styles: dialogStyles,
  };

  const waitForDisable = async (operationId: string) => {
    const timeoutMilliseconds = 5 * 60 * 1000;
    const startTime = Date.now();

    while (Date.now() - startTime < timeoutMilliseconds) {
      await new Promise((resolve) => window.setTimeout(resolve, config.pollingDelayMilliseconds));

      const result = await apiCall(
        `${props.resource.resourcePath}/${ApiEndpoint.Operations}/${operationId}`,
        HttpMethod.Get,
        wsAuth ? workspaceCtx.workspaceApplicationIdURI : undefined,
        undefined,
        ResultType.JSON,
      );

      // Check timeout again after the API request completes.
      if (Date.now() - startTime >= timeoutMilliseconds) {
        throw {
          userMessage:
            "Timed out while disabling the VM. The VM has not been deleted. Please check its status and try again.",
        };
      }

      const operation = result.operation as Operation;
      dispatch(addUpdateOperation(operation));

      const allStepsFinalized =
        Array.isArray(operation.steps) &&
        operation.steps.length > 0 &&
        operation.steps.every((step) => step.statusUpdateComplete);

      if (operation.status === "updated" && allStepsFinalized) {
        return;
      }

      if (failedStates.includes(operation.status)) {
        throw {
          userMessage: `TRE could not disable this VM. It has not been deleted. ${operation.message || ""}`,
        };
      }

      if (completedStates.includes(operation.status) && operation.status !== "updated") {
        throw {
          userMessage: `The VM disable operation finished with status "${operation.status}". The VM has not been deleted.`,
        };
      }
    }

    throw {
      userMessage:
        "Timed out while disabling the VM. The VM has not been deleted. Please check its status and try again.",
    };
  };

  const deleteCall = async () => {
    setLoading(LoadingState.Loading);
    let currentStep = disableBeforeDelete ? "disable" : "delete";

    try {
      if (disableBeforeDelete) {
        const disableResult = await apiCall(
          props.resource.resourcePath,
          HttpMethod.Patch,
          wsAuth ? workspaceCtx.workspaceApplicationIdURI : undefined,
          { isEnabled: false },
          ResultType.JSON,
          undefined,
          undefined,
          props.resource._etag,
        );

        dispatch(addUpdateOperation(disableResult.operation));
        await waitForDisable(disableResult.operation.id);
        currentStep = "delete";
      }

      const deleteResult = await apiCall(
        props.resource.resourcePath,
        HttpMethod.Delete,
        wsAuth ? workspaceCtx.workspaceApplicationIdURI : undefined,
        undefined,
        ResultType.JSON,
      );

      dispatch(addUpdateOperation(deleteResult.operation));
      props.onDismiss();
    } catch (err: any) {
      const error = err && typeof err === "object" ? err : {};
      error.userMessage =
        error.userMessage ||
        (currentStep === "disable"
          ? "Failed to disable the VM. It has not been deleted."
          : "Failed to delete resource");

      setApiError(error as APIError);
      setLoading(LoadingState.Error);
    }
  };

  return (
    <Dialog hidden={false} onDismiss={() => props.onDismiss()} dialogContentProps={deleteProps} modalProps={modalProps}>
      {loading === LoadingState.Ok && (
        <DialogFooter>
          <PrimaryButton text="Delete" onClick={() => deleteCall()} />
          <DefaultButton text="Cancel" onClick={() => props.onDismiss()} />
        </DialogFooter>
      )}
      {loading === LoadingState.Loading && (
        <Spinner
          label={disableBeforeDelete ? "Disabling VM before deletion..." : "Sending request..."}
          ariaLive="assertive"
          labelPosition="right"
        />
      )}
      {loading === LoadingState.Error && <ExceptionLayout e={apiError} />}
    </Dialog>
  );
};
